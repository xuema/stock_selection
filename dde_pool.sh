#!/bin/bash
# DDE 盘后推荐池（新浪口径），15:45 launchd 触发
cd /Users/skyler/workspace/stock_selection || exit 1
/usr/bin/python3 strategy/dde_pool.py >> cron.log 2>&1
rc=$?
if [ $rc -eq 0 ] && [ -f docs/dde_pool_data.json ]; then
  git add docs/dde_pool.html docs/dde_pool_data.json output/strategy/dde_pool >> cron.log 2>&1
  if ! git diff --cached --quiet; then
    git commit -m "chore: DDE 盘后池 $(date +%F)" >> cron.log 2>&1
    for i in 1 2 3; do
      git push origin main >> cron.log 2>&1 && break
      sleep 5
      git pull --rebase origin main >> cron.log 2>&1
    done
  fi
fi
