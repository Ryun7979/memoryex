# check_model.py
"""post.py の GEMINI_MODELS が API 上で利用可能かを確認する。

モデル一覧は post.py から読み取る（二重管理しない）。
post.py は import 時に多数の環境変数を要求するため、import せず ast で定義だけ抽出する。
"""
import ast
import os
import sys
import urllib.error
import urllib.request

POST_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "post.py")


def load_models(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "GEMINI_MODELS" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    sys.exit(f"GEMINI_MODELS が {path} に見つかりません")


def main() -> int:
    api_key = os.environ.get("GEMINI_API_KEY") or input("GEMINI_API_KEY を入力: ").strip()
    ng = 0
    for model in load_models(POST_PY):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}?key={api_key}"
        try:
            with urllib.request.urlopen(url, timeout=10):
                print(f"OK  : {model}")
        except urllib.error.HTTPError as e:
            print(f"NG ({e.code}): {model}")
            ng += 1
        except urllib.error.URLError as e:
            print(f"ERR ({e.reason}): {model}")
            ng += 1
    return 1 if ng else 0


if __name__ == "__main__":
    sys.exit(main())
