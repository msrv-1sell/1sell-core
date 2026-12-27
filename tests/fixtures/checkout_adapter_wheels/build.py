"""Build standalone fixture wheels from local sources without a registry."""

from pathlib import Path
import sys
from zipfile import ZipFile

source = Path(__file__).parent
out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
for name, original, kind, factory, version in (
    ("fixture_pay", "fixture_pay", "payment", "Payment", "1.0.0"),
    ("fixture_pay_v2", "fixture_pay", "payment", "Payment", "1.0.1"),
    ("fixture_ship", "fixture_ship", "shipping", "Shipping", "1.0.0"),
):
    dist = f"{name}-{version}.dist-info"
    code = (source / f"{original}.py").read_bytes().replace(b"1.0.0", version.encode())
    with ZipFile(out / f"{name}-{version}-py3-none-any.whl", "w") as wheel:
        files = {
            f"{name}.py": code,
            f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n",
            f"{dist}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            f"{dist}/entry_points.txt": f"[onesell.checkout.{kind}.v1]\n{original.replace('_', '-')} = {name}:{factory}\n",
        }
        for path, body in files.items():
            wheel.writestr(path, body)
        wheel.writestr(
            f"{dist}/RECORD",
            "".join(f"{path},,\n" for path in (*files, f"{dist}/RECORD")),
        )
