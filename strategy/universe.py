"""股票池枚举 —— 统一剔除 data_cache_daily 里的非个股 CSV（指数文件也被放在该目录做基准）。"""
import glob
import os

INDEX_CODES = {"000300"}  # 沪深300指数: daily_screen.sh Step 0 写入, 供 RSP/Pro 当基准


def list_stock_csvs(data_dir):
    return sorted(
        p for p in glob.glob(os.path.join(data_dir, "*.csv"))
        if os.path.splitext(os.path.basename(p))[0] not in INDEX_CODES
    )
