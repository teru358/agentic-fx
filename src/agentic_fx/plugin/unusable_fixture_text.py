"""plugin の test で使えない fixture の名前と文。gate の pytest と事前の検査が共有する。"""

NAMES = ("tmp_path", "tmpdir", "capfd", "capfdbinary")


def message(name: str) -> str:
    return (f"fixture '{name}' は plugin の test では使えません。gate の test は file を"
            "書けない隔離の中で動きます。入力の表を組み立てて返り値を確かめる形にしてください")
