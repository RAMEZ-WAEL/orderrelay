#!/bin/sh
# Runs the store's real background queue. Webhook deliveries are Action Scheduler jobs.
cd /var/www/html || exit 1
until wp plugin is-active woocommerce 2>/dev/null; do sleep 3; done
echo "scheduler: ready"
n=0
while true; do
    wp action-scheduler run --batch-size=50 --batches=2 --force --quiet || echo "scheduler: queue run failed"
    n=$((n + 1))
    [ $((n % 20)) -eq 0 ] && wp cron event run --due-now --quiet
    sleep 2
done
