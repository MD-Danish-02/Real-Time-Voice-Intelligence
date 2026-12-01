import difflib
from pathlib import Path

root = Path.cwd()
snapshot = root / ".backups/piper-male-swap-20261121-164620"
files = [
    ".env", ".env.example", "apps/api/app/core/config.py", "apps/api/Dockerfile",
    "apps/api/app/providers/voice/groq_adapters.py", "apps/api/tests/test_piper_tts.py",
    "apps/api/test_voice_quality_unit.py", "apps/api/test_voice_audio_regressions.py",
    "apps/api/tests/test_voice_pipeline_regressions.py", "apps/api/tests/test_plivo_stream.py",
    "apps/api/tests/test_groq_adapters.py",
]
parts = ["# Restore only this task's edits to the pre-edit snapshot. No secret .env values are included.\n"]
for rel in files:
    old = (snapshot / "files" / rel).read_text(encoding="utf-8").splitlines(keepends=True)
    current = (root / rel).read_text(encoding="utf-8").splitlines(keepends=True)
    parts.extend(difflib.unified_diff(current, old, fromfile="a/" + rel, tofile="b/" + rel, n=0))
    parts.append("\n")
(snapshot / "restore_changes.patch").write_text("".join(parts), encoding="utf-8")
print("Restore patch created for", len(files), "edited files; bytes:", (snapshot / "restore_changes.patch").stat().st_size)
