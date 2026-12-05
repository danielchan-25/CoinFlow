#!/usr/bin/env python3
"""今日头条任务命令行入口。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from droidfleet.apps.toutiao import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
