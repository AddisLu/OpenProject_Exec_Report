# -*- coding: utf-8 -*-
"""
run_dashboard.py — 高階治理報表啟動器（雙擊此檔）
埠 8504，開啟瀏覽器。純 Python 3.8.10+，零第三方套件。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    import dashboard
    dashboard.main()
