"""ログに個人データを出してよいかの判定。"""

import os


def show_private() -> bool:
    """DEBUG_MODE を付けたローカル実行のときだけ True。

    公開リポジトリの Actions ログは誰でも読めるため、Actions では DEBUG でも False。
    """
    debug = os.environ.get("DEBUG_MODE", "").lower() in ("1", "true", "yes")
    return debug and os.environ.get("GITHUB_ACTIONS", "").lower() != "true"
