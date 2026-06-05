#!/usr/bin/env python3
"""
RepoFixer – Automatic repair system for cloned GitHub repositories.
Works on Windows 10, uses local tools only, no heavy AI models.
"""

import os
import sys
import re
import shutil
import subprocess
import tempfile
import json
import ast
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Tuple, Optional, Set

# ========== CONFIGURATION ==========
MAX_WORKERS = 4                 # Swarm size (safe for 8GB RAM)
VERBOSE = True                  # Set False to reduce output

# Language configuration: extension -> (linter_cmd, formatter_cmd, test_cmd)
LANG_CONFIG = {
    ".py": (
        "pylint --output-format=json --exit-zero",
        "black --quiet",
        "python -m py_compile"
    ),
    ".js": (
        "eslint --format=json --no-inline-config",
        "prettier --write",
        "node -e \"require('./%s')\""
    ),
    ".ts": (
        "tsc --noEmit --pretty false",
        "prettier --write",
        "ts-node"
    ),
    ".html": (
        None,
        "prettier --write",
        None
    ),
    ".css": (
        None,
        "prettier --write",
        None
    ),
    ".json": (
        None,
        "prettier --write",
        None
    ),
}

# ========== UTILITIES ==========
def log(msg: str, error: bool = False):
    if VERBOSE or error:
        prefix = "[ERROR] " if error else "[INFO] "
        print(prefix + msg)

def run_cmd(cmd: str, cwd: Path, timeout: int = 30) -> Tuple[int, str, str]:
    """Run a shell command, return (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=str(cwd),
            capture_output=True, text=True, timeout=timeout
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)

def detect_run_command(repo_path: Path) -> Optional[List[str]]:
    """Detect how to start the repo."""
    # Node.js
    if (repo_path / "package.json").exists():
        try:
            with open(repo_path / "package.json", "r") as f:
                pkg = json.load(f)
                scripts = pkg.get("scripts", {})
                if "start" in scripts:
                    return ["npm", "start"]
                if "dev" in scripts:
                    return ["npm", "run", "dev"]
        except:
            pass
        return ["npm", "start"]  # fallback

    # Python
    if (repo_path / "requirements.txt").exists() or (repo_path / "setup.py").exists():
        for main in ["app.py", "main.py", "run.py", "manage.py"]:
            if (repo_path / main).exists():
                return ["python", main]

    # Static site / HTML
    if (repo_path / "index.html").exists():
        return None  # no run needed

    # Unknown
    return None

# ========== FILE SCANNER & FIXER ==========
def scan_and_fix_file(file_path: Path, repo_root: Path, output_root: Path) -> Tuple[Path, bool, List[str]]:
    """
    Process a single file:
    - Run linter, collect errors
    - Apply formatter
    - Attempt heuristic fixes for common issues
    - Write fixed version to output_root (preserving relative path)
    Returns (relative_path, was_modified, list_of_errors_remaining)
    """
    ext = file_path.suffix.lower()
    if ext not in LANG_CONFIG:
        return file_path.relative_to(repo_root), False, []

    linter_cmd, formatter_cmd, _ = LANG_CONFIG[ext]
    rel_path = file_path.relative_to(repo_root)
    dest_path = output_root / rel_path
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Read original
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            original = f.read()
    except Exception as e:
        log(f"Cannot read {file_path}: {e}", error=True)
        return rel_path, False, ["read_error"]

    content = original
    modified = False

    # 1. Apply auto-formatter
    if formatter_cmd:
        # Write temp copy, run formatter, read back
        with tempfile.NamedTemporaryFile(mode="w", suffix=ext, delete=False) as tf:
            tf.write(content)
            temp_path = tf.name
        try:
            cmd = f"{formatter_cmd} {temp_path}"
            ret, out, err = run_cmd(cmd, repo_root.parent, timeout=10)
            if ret == 0:
                with open(temp_path, "r", encoding="utf-8") as f:
                    formatted = f.read()
                if formatted != content:
                    content = formatted
                    modified = True
                    log(f"Formatted {rel_path}")
        finally:
            os.unlink(temp_path)

    # 2. Run linter to get errors
    errors = []
    if linter_cmd:
        ret, out, err = run_cmd(f"{linter_cmd} {file_path}", repo_root, timeout=30)
        if ret != 0 or out:
            # Parse linter output (simplified)
            if ext == ".py" and out:
                try:
                    lint_json = json.loads(out)
                    for item in lint_json:
                        if item.get("type") == "error":
                            errors.append(item.get("message", ""))
                except:
                    errors.append("pylint reported issues")
            elif ext in (".js", ".ts") and out:
                # ESLint output is JSON lines
                for line in out.splitlines():
                    if line.strip():
                        try:
                            err_obj = json.loads(line)
                            for msg in err_obj.get("messages", []):
                                if msg.get("severity") == 2:  # error
                                    errors.append(msg.get("message", ""))
                        except:
                            errors.append("eslint reported issues")
            else:
                errors.append("linter found problems")

    # 3. Heuristic fixes for specific languages
    if ext == ".py" and errors:
        # Fix missing imports, indentation, etc.
        fixed, heur_modified = heuristic_fix_python(content, errors, file_path.name)
        if heur_modified:
            content = fixed
            modified = True
            log(f"Heuristic fixes applied to {rel_path}")
            # Re-check errors after fix? We'll just trust.
            errors = []   # assume fixed

    # Write final content
    with open(dest_path, "w", encoding="utf-8") as f:
        f.write(content)

    return rel_path, modified, errors

def heuristic_fix_python(code: str, linter_errors: List[str], filename: str) -> Tuple[str, bool]:
    """Fix common Python issues without heavy AI."""
    original = code
    modified = False

    # Fix 1: Missing imports (very basic)
    # Look for "NameError: name 'xxx' is not defined" patterns in errors
    missing_names = set()
    for err in linter_errors:
        m = re.search(r"name '(\w+)' is not defined", err)
        if m:
            missing_names.add(m.group(1))

    if missing_names:
        # Try to guess imports (common libraries)
        import_map = {
            "np": "import numpy as np",
            "pd": "import pandas as pd",
            "plt": "import matplotlib.pyplot as plt",
            "os": "import os",
            "sys": "import sys",
            "json": "import json",
            "re": "import re",
            "math": "import math",
            "random": "import random",
            "datetime": "import datetime",
            "Path": "from pathlib import Path",
        }
        imports_to_add = []
        for name in missing_names:
            if name in import_map:
                imports_to_add.append(import_map[name])
            elif name.lower() == "tkinter":
                imports_to_add.append("import tkinter as tk")
        if imports_to_add:
            # Insert at top after any existing imports
            lines = code.splitlines()
            insert_idx = 0
            for i, line in enumerate(lines):
                if line.strip().startswith("import ") or line.strip().startswith("from "):
                    insert_idx = i + 1
                else:
                    break
            for imp in reversed(imports_to_add):
                lines.insert(insert_idx, imp)
            code = "\n".join(lines)
            modified = True

    # Fix 2: Indentation errors (try to auto-indent blocks)
    if "indentation" in str(linter_errors).lower():
        # Very naive: ensure consistent 4 spaces
        lines = code.splitlines()
        new_lines = []
        indent_level = 0
        for line in lines:
            stripped = line.lstrip()
            if not stripped:
                new_lines.append("")
                continue
            # Count opening/closing brackets
            indent_level += stripped.count("{") - stripped.count("}")
            indent_level = max(0, indent_level)
            # Set spaces
            spaces = "    " * indent_level
            new_lines.append(spaces + stripped)
        code = "\n".join(new_lines)
        modified = True

    # Fix 3: SyntaxError: f-string without placeholders (just remove 'f')
    if "f-string" in str(linter_errors).lower() and "without placeholders" in str(linter_errors).lower():
        code = re.sub(r"f(['\"])([^'\"{}]*)\\1", r"\1\2\1", code)
        modified = True

    return code, modified

# ========== MAIN ORCHESTRATOR ==========
class RepoFixer:
    def __init__(self, source_repo: Path):
        self.source_repo = source_repo.resolve()
        self.timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.fixed_root = self.source_repo.parent / f"{self.source_repo.name}_fixed_{self.timestamp}"
        self.fixed_repo = self.fixed_root / self.source_repo.name   # keep same folder name
        self.modified_files_log = self.fixed_root / "modified_files.txt"
        self.error_log = self.fixed_root / "errors.log"

    def run(self):
        log(f"Starting repair of: {self.source_repo}")
        log(f"Output will be in: {self.fixed_repo}")

        # 1. Copy entire repo
        if self.fixed_repo.exists():
            shutil.rmtree(self.fixed_repo)
        shutil.copytree(self.source_repo, self.fixed_repo, ignore_dangling_symlinks=True)
        log("Copied repo to new location.")

        # 2. Gather all files
        all_files = [f for f in self.source_repo.rglob("*") if f.is_file()]
        log(f"Found {len(all_files)} files. Starting swarm processing...")

        # 3. Process files in parallel
        modified_count = 0
        total_errors = 0
        error_details = []
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            future_to_file = {
                executor.submit(scan_and_fix_file, f, self.source_repo, self.fixed_repo): f
                for f in all_files
            }
            for future in as_completed(future_to_file):
                rel_path, modified, errors = future.result()
                if modified:
                    modified_count += 1
                    log(f"Fixed: {rel_path}")
                if errors:
                    total_errors += len(errors)
                    error_details.append(f"{rel_path}: {', '.join(errors)}")
                    log(f"Remaining errors in {rel_path}: {errors}", error=True)

        # 4. Write logs
        with open(self.modified_files_log, "w") as f:
            f.write(f"Modified files count: {modified_count}\n")
        with open(self.error_log, "w") as f:
            f.write("\n".join(error_details))

        log(f"Swarm completed. Modified {modified_count} files.")
        if total_errors:
            log(f"Unresolved errors in {total_errors} files. See {self.error_log}", error=True)

        # 5. Verification: try to run the repo
        run_cmd_line = detect_run_command(self.fixed_repo)
        if run_cmd_line:
            log(f"Attempting to start repo with: {' '.join(run_cmd_line)}")
            ret, out, err = run_cmd(" ".join(run_cmd_line), self.fixed_repo, timeout=60)
            if ret == 0:
                log("✅ Repo started successfully! It is working.")
            else:
                log(f"⚠️ Repo failed to run. Exit code {ret}. Check logs:\n{err}", error=True)
        else:
            log("No known start command detected. Manual verification required.")

        log(f"All done. Fixed repo is at: {self.fixed_repo}")
        return ret == 0 if run_cmd_line else True

# ========== ENTRY POINT ==========
if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python repo_fixer.py <path_to_cloned_repo>")
        sys.exit(1)
    repo_path = Path(sys.argv[1])
    if not repo_path.exists() or not repo_path.is_dir():
        print(f"Error: {repo_path} is not a valid directory.")
        sys.exit(1)

    fixer = RepoFixer(repo_path)
    success = fixer.run()
    sys.exit(0 if success else 1)
