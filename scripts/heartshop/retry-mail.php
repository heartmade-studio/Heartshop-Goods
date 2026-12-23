<?php
declare(strict_types=1);
// Install outside the public document root. Never expose as an HTTP endpoint.
if (PHP_SAPI !== 'cli') { http_response_code(404); exit(1); }
if ($argc!==3 || !in_array($argv[1],['--status','--send','--check'],true) || !str_starts_with($argv[2],'/') || !is_file($argv[2])) {
    fwrite(STDERR,"Usage: php retry-mail.php --status|--send|--check /absolute/public/heartshop/api/lib.php\n");exit(2);
}
require $argv[2];
try {
    if ($argv[1]==='--status') {
        $q=db()->query('SELECT status,COUNT(*) AS count,MAX(attempts) AS max_attempts FROM mail_outbox GROUP BY status');
        $rows=[];while($row=$q->fetchArray(SQLITE3_ASSOC))$rows[]=$row;
        echo json_encode(['queue'=>$rows,'note'=>'sent means accepted by local mail transport, not delivered']).PHP_EOL;
        exit;
    }
    if ($argv[1]==='--check') {
        // Silent while healthy: any output makes cron mail it to MAILTO. Only order numbers, counts and ages identify pending payments.
        $now=time();
        $q=db()->querySingle('SELECT COUNT(*) AS unsent, MIN(created_at) AS oldest, MAX(attempts) AS attempts FROM mail_outbox WHERE status<>\'sent\'',true);
        $problems=[];
        if ((int)$q['unsent']>0 && $now-(int)$q['oldest']>900) $problems[]="{$q['unsent']} unsent, oldest ".intdiv($now-(int)$q['oldest'],60).' min';
        if ((int)$q['attempts']>=3) $problems[]="a message failed {$q['attempts']} times";
        $errors=dirname(privatePath()).'/mail-worker.err';
        clearstatcache();
        if (is_file($errors) && filesize($errors)>0 && $now-filemtime($errors)<3600) $problems[]='worker errors in the last hour (mail-worker.err)';
        // An order is listed only on its own evidence: PAYMOVE reports it completed and no
        // signed refund of that transaction is stored.
        $stuck=db()->query('SELECT o.id, '.SQL_NOW.'-o.created_at AS age FROM orders o
            WHERE o.status="pending" AND o.created_at<'.SQL_NOW.'-900
                AND json_extract(o.data,"$.payment_observation.status")="COMPLETED"
                AND NOT EXISTS (SELECT 1 FROM refunded_transactions r
                    WHERE r.scope=json_extract(o.data,"$.snapshot.payment_scope")
                    AND r.parent_order_id=json_extract(o.data,"$.payment_observation.order_id"))
            ORDER BY o.created_at,o.id');
        $alert=false;
        while ($row=$stuck->fetchArray(SQLITE3_ASSOC)) {
            echo orderNumber((int)$row['id']).' pending '.intdiv((int)$row['age'],60).' min'.PHP_EOL;
            $alert=true;
        }
        // A signed completion matching no order says nothing about any particular one, so it is
        // counted on its own for a day. A refunded transaction needs nothing; a second charge stays.
        $unmatched=db()->querySingle('SELECT COUNT(*) AS count, MIN(received_at) AS oldest FROM signed_completions c
            WHERE c.matched_order IS NULL AND c.received_at BETWEEN '.SQL_NOW.'-86400 AND '.SQL_NOW.'-900
                AND NOT EXISTS (SELECT 1 FROM refunded_transactions r WHERE r.scope=c.scope AND r.parent_order_id=c.provider_id)',true);
        if ((int)$unmatched['count']>0) {
            echo "{$unmatched['count']} signed PAYMOVE payment(s) not matched to an order, oldest "
                .intdiv($now-(int)$unmatched['oldest'],60).' min'.PHP_EOL;
            $alert=true;
        }
        if (!$problems) exit($alert?1:0);
        echo 'Heartshop mail alert for '.shopOrigin().': '.implode('; ',$problems).'. Mail may not be reaching customers.'.PHP_EOL;
        exit(1);
    }
    // One sending process per shop, even when mail() blocks past a row lease.
    $lockPath=dirname(privatePath()).'/mail-worker.lock';
    if (is_link($lockPath)) throw new RuntimeException('Unsafe worker lock');
    $lock=fopen($lockPath,'c');
    if (!$lock || !flock($lock,LOCK_EX|LOCK_NB)) { fwrite(STDERR,"Worker busy\n");exit(3); }
    $due=db()->query('SELECT order_id FROM confirmation_checks WHERE next_at<='.SQL_NOW.' ORDER BY next_at, rowid LIMIT 8');
    $ids=[]; while ($row=$due->fetchArray(SQLITE3_ASSOC)) $ids[]=$row['order_id'];
    $due->finalize();
    foreach ($ids as $id) {
        try { checkSignedCompletion($id); } catch (Throwable $e) { logError($e,'confirmation_check'); }
    }
    $counts=processMailQueue(null,20);
    echo json_encode($counts).PHP_EOL;
    exit($counts['failed']>0?1:0);
} catch(Throwable $e) {
    logError($e,'mail_worker');fwrite(STDERR,"Worker failed; inspect protected operator logs\n");exit(1);
}
