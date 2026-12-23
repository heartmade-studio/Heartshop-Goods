#!/usr/bin/env python3
"""Regressions: refunds, the mail queue and the operator check. Offline: synthetic
credentials, a stand-in transport and status lookup. Every section runs on its own
empty database, so one failure does not hide the others."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUYER, SELLER = 'buyer@example.invalid', 'merchant@example.invalid'
ENV = f"""PAYMOVE_API_KEY=synthetic-only
PAYMOVE_PRODUCT_ID=fixture
PAYMOVE_WEBHOOK_SECRET=synthetic-only
MAIL_FROM=shop@example.invalid
MERCHANT_EMAIL={SELLER}
SHOP_ORIGIN=https://shop.example.com
"""

PRELUDE = r"""<?php
declare(strict_types=1);
$_SERVER['DOCUMENT_ROOT']=getcwd().'/public';
require 'public/heartshop/api/lib.php';
$place=function(string $k): array {
    $input=['offer'=>'1','qty'=>1,'email'=>'buyer@example.invalid','phone'=>'500600700','name'=>'Test Buyer',
        'delivery'=>'kurier','street'=>'Test 1','postcode'=>'00-001','city'=>'Test','invoice'=>false,'terms'=>true];
    $made=prepareCheckout($input,str_repeat($k,32),fn()=>'https://pay.sandbox.paymove.io/fixture/Ab12345678');
    return findOrder($made['orderId']);
};
$paid=fn(array $o,string $tx)=>applyPaymentEvent(['externalId'=>$o['external_id'],'orderId'=>$tx,'price'=>$o['total'],'status'=>'COMPLETED']);
$refund=fn(string $id,string $tx)=>applyRefundEvent(['externalId'=>$id,'orderId'=>'refund-of-'.$tx,'parentOrderId'=>$tx,'status'=>'COMPLETED']);
$signed=fn(array $o,string $tx)=>recordSignedCompletion(['orderId'=>$tx,'price'=>$o['total'],'paymentMethod'=>'BLIK']);
$status=fn(array $o)=>findOrder($o['external_id'])['status'];
$mails=function(array $o): array {
    $q=db()->query('SELECT recipient,subject,status,attempts FROM mail_outbox WHERE order_external_id="'.$o['external_id'].'" ORDER BY id');
    $out=[];while($m=$q->fetchArray(SQLITE3_ASSOC))$out[]=$m;return $out;
};
// Makes every queued or leased message due again.
$due=fn()=>db()->exec('UPDATE mail_outbox SET next_attempt_at=0,lease_until=0 WHERE status<>"sent"');
// A transport that accepts everything and remembers what left the shop.
$out=[];
$accept=function($to,$subject) use (&$out) { $out[]=[$to,$subject];return true; };
"""


class Shop:
    def __init__(self, temp):
        self.repo = temp / 'repo'
        shutil.copytree(ROOT, self.repo, ignore=shutil.ignore_patterns('.git', 'var', 'private', '__pycache__', '.factory'))
        shutil.copy2(ROOT / 'tests/fixtures/core-config.php', self.repo / 'public/heartshop/api/config.php')
        private = temp / 'private'
        private.mkdir(mode=0o700)
        self.env_file = private / '.env'
        self.env_file.write_text(ENV)
        self.env_file.chmod(0o600)
        self.env = {**os.environ, 'HEARTSHOP_ENV_FILE': str(self.env_file), 'HEARTSHOP_ORIGIN': ''}

    def php(self, code):
        (self.repo / 'probe.php').write_text(PRELUDE + code)
        run = subprocess.run(['php', 'probe.php'], cwd=self.repo, env=self.env, capture_output=True, text=True)
        assert run.returncode == 0, (run.stdout + run.stderr)[-1500:]
        return json.loads(run.stdout)

    def worker(self, mode):
        return subprocess.run(['php', 'scripts/heartshop/retry-mail.php', mode, str(self.repo / 'public/heartshop/api/lib.php')],
                              cwd=self.repo, env=self.env, capture_output=True, text=True)


def only_refund_notice(sent):
    return len(sent) == 1 and sent[0][0] == SELLER and sent[0][1].startswith('Zwrot płatności')


def refund_drops_waiting_mail(shop):
    r = shop.php(r"""
$o=$place('a');$paid($o,'tx-a');$refund($o['external_id'],'tx-a');processMailQueue($accept,50);
$o2=$place('b');$paid($o2,'tx-b');processMailQueue($accept,50);$refund($o2['external_id'],'tx-b');
$early=$out;$out=[];
// A rejected message waits for a retry when the refund arrives.
$o3=$place('c');$paid($o3,'tx-c');$due();processMailQueue(fn()=>false,50);
$refund($o3['external_id'],'tx-c');$due();processMailQueue($accept,50);
echo json_encode(['before'=>array_slice($early,0,1),'first'=>$mails($o),'sent'=>$mails($o2),'retried'=>$mails($o3)]);""")
    assert only_refund_notice(r['before']), f"only the refund notice may leave: {r['before']}"
    assert len(r['first']) == 1, f"unsent payment mail stays queued: {r['first']}"
    assert [m['status'] for m in r['sent'][:2]] == ['sent', 'sent'] and len(r['sent']) == 3, f"sent mail leaves the record: {r['sent']}"
    assert len(r['retried']) == 1, f"mail waiting for a retry stays queued: {r['retried']}"


def refund_while_mail_is_in_flight(shop):
    r = shop.php(r"""
// The buyer mail is being sent when the refund arrives, and the transport rejects it.
$o=$place('a');$paid($o,'tx-a');$first=true;
$sender=function($to,$subject) use (&$first,$refund,$o,$accept) {
    if($first){$first=false;$refund($o['external_id'],'tx-a');return false;}
    return $accept($to,$subject);
};
processMailQueue($sender,50);$due();processMailQueue($sender,50);
$rejected=['out'=>$out,'rows'=>$mails($o)];
// Same moment, but the transport accepts: the record of what left the shop stays.
$o2=$place('b');$paid($o2,'tx-b');$first=true;
processMailQueue(function() use (&$first,$refund,$o2) { if($first){$first=false;$refund($o2['external_id'],'tx-b');}return true; },50);
// A worker that died mid-send leaves an expired lease behind.
$o3=$place('c');$paid($o3,'tx-c');
db()->exec('UPDATE mail_outbox SET status="sending",lease_token="dead",lease_until=0 WHERE order_external_id="'.$o3['external_id'].'" AND recipient="buyer@example.invalid"');
$refund($o3['external_id'],'tx-c');$out=[];processMailQueue($accept,50);
echo json_encode(['rejected'=>$rejected,'accepted'=>$mails($o2),'abandoned'=>$out]);""")
    assert only_refund_notice(r['rejected']['out']), f"a rejected payment mail is retried after the refund: {r['rejected']['out']}"
    assert [m['status'] for m in r['rejected']['rows']] == ['sent'], f"rejected payment mail stays queued: {r['rejected']['rows']}"
    buyer = [m for m in r['accepted'] if m['recipient'] == BUYER]
    assert [m['status'] for m in buyer] == ['sent'], f"an accepted mail is not recorded as sent: {r['accepted']}"
    assert only_refund_notice(r['abandoned']), f"an abandoned send is repeated after the refund: {r['abandoned']}"


def mail_retries_and_recording(shop):
    r = shop.php(r"""
$o=$place('a');$paid($o,'tx-a');$counts=processMailQueue(fn()=>false,1);$retry=$mails($o)[0];
$due();processMailQueue($accept,50);
// Failing to record an accepted message is not a rejection by the transport.
$o2=$place('b');$paid($o2,'tx-b');
db()->exec('CREATE TRIGGER no_record BEFORE UPDATE OF status ON mail_outbox WHEN NEW.status="sent" BEGIN SELECT RAISE(ABORT,"disk"); END');
$first=true;
$unrecorded=processMailQueue(function() use (&$first,$refund,$o2) { if($first){$first=false;$refund($o2['external_id'],'tx-b');}return true; },1);
echo json_encode(['counts'=>$counts,'retry'=>$retry,'unrecorded'=>$unrecorded,'rows'=>$mails($o2)]);""")
    assert r['counts']['failed'] == 1 and r['retry']['status'] == 'pending', f"a rejected mail must be queued again: {r}"
    buyer = [m for m in r['rows'] if m['recipient'] == BUYER]
    assert r['unrecorded']['failed'] == 1 and [m['status'] for m in buyer] == ['sending'], \
        f"an accepted but unrecorded mail must keep its row and lease: {r['unrecorded']} {r['rows']}"


def early_refund_keeps_order_scope(shop):
    order = shop.php("$o=$place('a');echo json_encode($o['external_id']);")
    shop.env_file.write_text(ENV.replace('PAYMOVE_PRODUCT_ID=fixture', 'PAYMOVE_PRODUCT_ID=switched'))
    r = shop.php(f"""
$o=findOrder('{order}');$refund($o['external_id'],'tx-a');$paid($o,'tx-a');
echo json_encode($status($o));""")
    assert r == 'refunded', f'an early refund is lost after a PAYMOVE product change: order is {r}'


def refunded_status_reconciles(shop):
    r = shop.php(r"""
$read=fn(array $o,string $seen,string $tx)=>checkSignedCompletion($o['external_id'],fn()=>['status'=>$seen,'orderId'=>$tx]);
$o=$place('a');$signed($o,'tx-a');$read($o,'REFUNDED','tx-a');
$o2=$place('b');$refund('','tx-b');$read($o2,'REFUNDED','tx-b');$unsigned=$status($o2);
$o3=$place('c');$signed($o3,'tx-c');$refund('','tx-c');$read($o3,'REFUNDED','tx-c');
$o4=$place('d');$signed($o4,'tx-d');$read($o4,'COMPLETED','tx-d');
echo json_encode(['alone'=>$status($o),'refundOnly'=>$unsigned,'both'=>$status($o3),'mail'=>$mails($o3),'completed'=>$status($o4),
    'matched'=>db()->querySingle('SELECT matched_order FROM signed_completions WHERE provider_id="tx-d"')===$o4['external_id']]);""")
    assert r['alone'] == 'pending', 'an unsigned REFUNDED status without a signed refund changes nothing'
    assert r['refundOnly'] == 'pending', 'without a signed completion the order is unchanged'
    assert r['both'] == 'refunded', f"signed completion and signed refund stay unreconciled: order is {r['both']}"
    assert [m['recipient'] for m in r['mail']] == [SELLER], f"only the seller hears of it: {r['mail']}"
    assert r['completed'] == 'paid' and r['matched'], f'a signed completion must still bind its order: {r}'


def sql_fits_older_sqlite(shop):
    hits = [f'{p.relative_to(ROOT)}: {word}' for folder in ['public/heartshop/api', 'scripts/heartshop']
            for p in sorted((ROOT / folder).rglob('*.php')) for word in ['unixepoch(', 'RETURNING']
            if word in p.read_text()]
    assert not hits, 'SQL needs a newer SQLite than some PHP 8.2 hosts have: ' + ', '.join(hits)
    # The worker still picks up due checks only. Neither order exists, so nothing is looked up.
    shop.php("""db()->exec('INSERT INTO confirmation_checks(order_id,next_at) VALUES("due",0),("later",9999999999)');
echo json_encode(true);""")
    run = shop.worker('--send')
    assert run.returncode == 0, run.stdout + run.stderr
    left = shop.php("echo json_encode(db()->querySingle('SELECT group_concat(order_id) FROM confirmation_checks'));")
    assert left == 'later', f'due confirmation checks: {left}'


AGE_COMPLETIONS = "db()->exec('UPDATE signed_completions SET received_at=received_at-1200');"
AGE_ORDERS = "db()->exec('UPDATE orders SET created_at=created_at-3000,payment_link_served_at=payment_link_served_at-3000');"
UNMATCHED = r'\b{} signed PAYMOVE payment\(s\) not matched'


def check_lists_only_own_evidence(shop):
    r = shop.php(r"""
$observe=function(array $o,string $tx) {
    db()->exec('UPDATE orders SET data=json_set(data,"$.payment_observation",json(\'{"status":"COMPLETED","order_id":"'.$tx.'","at":1}\')) WHERE external_id="'.$o['external_id'].'"');
};
$a=$place('a');$b=$place('b');$c=$place('c');$d=$place('d');
""" + AGE_ORDERS + r"""
$observe($c,'tx-c');$observe($d,'tx-d');$refund($d['external_id'],'tx-d');
$signed($a,'tx-nobody');""" + AGE_COMPLETIONS + r"""
$signed($a,'tx-recent');
echo json_encode(['a'=>$a['number'],'b'=>$b['number'],'c'=>$c['number'],'d'=>$d['number']]);""")
    run = shop.worker('--check')
    assert run.returncode == 1, run.stdout + run.stderr
    assert r['c'] + ' pending' in run.stdout, f'the order PAYMOVE reports completed is not listed: {run.stdout}'
    assert r['a'] not in run.stdout and r['b'] not in run.stdout, f'unrelated pending orders are listed: {run.stdout}'
    assert r['d'] not in run.stdout, f'an order whose transaction was refunded is listed: {run.stdout}'
    assert re.search(UNMATCHED.format(1), run.stdout), f'the unmatched completion is not counted: {run.stdout}'
    assert BUYER not in run.stdout and 'Test Buyer' not in run.stdout, 'no buyer data in the alert'


def check_is_quiet_for_refunded_transactions(shop):
    shop.php(r"""
$o=$place('a');$paid($o,'tx-a');$refund($o['external_id'],'tx-a');$signed($o,'tx-a');
$refund('','tx-b');$signed($o,'tx-b');processMailQueue($accept,50);
""" + AGE_ORDERS + AGE_COMPLETIONS + "echo json_encode(true);")
    run = shop.worker('--check')
    assert run.returncode == 0 and run.stdout == '', f'a refunded transaction raises an alert: {run.stdout}{run.stderr}'


def check_keeps_second_charge_visible(shop):
    shop.php(r"""
$o=$place('a');$paid($o,'tx-a');$signed($o,'tx-again');processMailQueue($accept,50);
""" + AGE_COMPLETIONS + "echo json_encode(true);")
    run = shop.worker('--check')
    assert run.returncode == 1 and re.search(UNMATCHED.format(1), run.stdout), \
        f'an unrefunded second charge must stay visible: {run.stdout}{run.stderr}'


failures = []
for section in [refund_drops_waiting_mail, refund_while_mail_is_in_flight, mail_retries_and_recording,
                early_refund_keeps_order_scope, refunded_status_reconciles, sql_fits_older_sqlite,
                check_lists_only_own_evidence, check_is_quiet_for_refunded_transactions,
                check_keeps_second_charge_visible]:
    with tempfile.TemporaryDirectory(prefix='heartshop-review-') as temp:
        try:
            section(Shop(Path(temp).resolve()))
            print(f'PASS {section.__name__}')
        except AssertionError as error:
            failures.append(section.__name__)
            print(f'FAIL {section.__name__}: {str(error)[:600]}')
if failures:
    raise SystemExit(f'{len(failures)} section(s) failed')
