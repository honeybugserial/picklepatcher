import os
import re
import sys
import shutil
import tempfile
import traceback
import subprocess
import tkinter as tk
from tkinter import filedialog

from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table
from rich.rule import Rule

import unwrap_bspatch_exe

# ============================================================
# CONFIG — edit these
# ============================================================
PATCH_EXT = ".bsdiff"           # patch files look like <name>.bsdiff
BACKUP_SUFFIX = ".bak-orig"     # original is saved as <name>.exe.bak-orig
PATCH_IN_PLACE = True           # True : patched file replaces the original (original -> .bak-orig)
                                # False: original untouched, patched file saved as <name>_patched.exe
OUTPUT_SUFFIX = "_patched"      # only used when PATCH_IN_PLACE is False
# ============================================================

console = Console()


# ------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------
def app_dir():
    """Return the directory of the real executable (or script)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def files_identical(a, b, chunk=1024 * 1024):
    """True if two files have identical contents."""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(chunk), fb.read(chunk)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def unique_path(path):
    """Return `path` if free, else the first free '<stem> (2)<ext>', '<stem> (3)<ext>', ..."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def unique_backup_path(path):
    """'<file>.bak-orig', or '<file>.bak-orig.2', '.3', ... if taken."""
    candidate = path + BACKUP_SUFFIX
    n = 2
    while os.path.exists(candidate):
        candidate = f"{path}{BACKUP_SUFFIX}.{n}"
        n += 1
    return candidate


def existing_backups(path):
    """All existing backups of `path` (<file>.bak-orig and numbered ones)."""
    directory, name = os.path.split(path)
    pattern = re.compile(re.escape(name + BACKUP_SUFFIX) + r"(\.\d+)?$", re.IGNORECASE)
    try:
        return [os.path.join(directory, f) for f in os.listdir(directory or ".") if pattern.match(f)]
    except OSError:
        return []


def ask_yes_no(question, default=False):
    hint = "\\[Y/n]" if default else "\\[y/N]"
    answer = console.input(f"[bold]{question} {hint} [/bold]").strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def remove_quietly(path):
    """Best-effort delete; ignore everything (missing, locked, permission)."""
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass


# ------------------------------------------------------------
# File pickers
# ------------------------------------------------------------
def pick_file(title, filetypes, initial_dir):
    """Show a tkinter open dialog. Returns a path or None."""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    path = filedialog.askopenfilename(title=title, filetypes=filetypes, initialdir=initial_dir)
    root.destroy()
    return os.path.normpath(path) if path else None


def select_input_file(base_dir):
    return pick_file("Select the original (input) binary",
                     [("Executables", "*.exe")], base_dir)


def select_patch_file(base_dir):
    return pick_file("Select the bsdiff patch file",
                     [("bsdiff patches", "*" + PATCH_EXT), ("All files", "*.*")], base_dir)


# ------------------------------------------------------------
# Auto-detect a patch + matching exe next to the script
# ------------------------------------------------------------
def _norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _match_score(patch_stem, exe_stem):
    """3 = same name, 2 = same ignoring case/punctuation, 1 = one name contains the other."""
    if patch_stem.lower() == exe_stem.lower():
        return 3
    p, e = _norm(patch_stem), _norm(exe_stem)
    if not p or not e:
        return 0
    if p == e:
        return 2
    if min(len(p), len(e)) >= 3 and (p in e or e in p):
        return 1
    return 0


# Earlier patcher outputs: "<name>_patched" and "<name>_patched (2)" etc.
_OUTPUT_NAME_RE = re.compile(re.escape(OUTPUT_SUFFIX) + r"( \(\d+\))?$", re.IGNORECASE)


def detect_pairs(base_dir):
    """Return [(score, patch_path, exe_path), ...] best matches first."""
    try:
        names = os.listdir(base_dir)
    except OSError:
        return []

    own_exe = os.path.basename(sys.executable).lower() if getattr(sys, "frozen", False) else ""
    skip = {own_exe, "bsdiff.exe", "bspatch.exe"}

    patches = [n for n in names if n.lower().endswith(PATCH_EXT)
               and os.path.isfile(os.path.join(base_dir, n))]
    exes = [n for n in names if n.lower().endswith(".exe")
            and n.lower() not in skip
            and not _OUTPUT_NAME_RE.search(os.path.splitext(n)[0])
            and os.path.isfile(os.path.join(base_dir, n))]

    pairs = []
    for p in patches:
        p_stem = p[: -len(PATCH_EXT)]
        for e in exes:
            score = _match_score(p_stem, os.path.splitext(e)[0])
            if score:
                pairs.append((score, os.path.join(base_dir, p), os.path.join(base_dir, e)))
    pairs.sort(key=lambda t: (-t[0], os.path.basename(t[1]).lower(), os.path.basename(t[2]).lower()))
    return pairs


def offer_detected_pair(base_dir):
    """Ask whether to use an auto-detected pair. Returns (exe, patch) or (None, None)."""
    pairs = detect_pairs(base_dir)
    if not pairs:
        return None, None

    if len(pairs) == 1:
        _, patch, exe = pairs[0]
        console.print("[bold]Detected[/bold] a patch and a matching binary next to the patcher:")
        console.print(f"  binary : [cyan]{os.path.basename(exe)}[/cyan]")
        console.print(f"  patch  : [cyan]{os.path.basename(patch)}[/cyan]\n")
        if ask_yes_no(f"Patch {os.path.basename(exe)} with {os.path.basename(patch)}?", default=True):
            return exe, patch
        console.print("[dim]OK, pick the files manually.[/dim]\n")
        return None, None

    table = Table(title="Detected patch / binary pairs", show_lines=False)
    table.add_column("#", style="bold", justify="right")
    table.add_column("Binary", style="cyan")
    table.add_column("Patch", style="cyan")
    table.add_column("Match", style="dim")
    labels = {3: "exact", 2: "name", 1: "partial"}
    for i, (score, patch, exe) in enumerate(pairs, 1):
        table.add_row(str(i), os.path.basename(exe), os.path.basename(patch), labels[score])
    console.print(table)

    while True:
        answer = console.input("[bold]Pick a number, or press Enter to choose files manually: [/bold]").strip()
        if not answer:
            console.print()
            return None, None
        if answer.isdigit() and 1 <= int(answer) <= len(pairs):
            _, patch, exe = pairs[int(answer) - 1]
            console.print()
            return exe, patch
        console.print(f"  [yellow]Enter 1-{len(pairs)}, or just Enter.[/yellow]")


# ------------------------------------------------------------
# Patching
# ------------------------------------------------------------
def extract_bspatch():
    """Extract bspatch.exe into a private temp folder. Returns (exe_path, temp_dir)."""
    temp_dir = tempfile.mkdtemp(prefix="picklePatcher_")
    with Progress(SpinnerColumn(), TextColumn("[cyan]{task.description}"),
                  console=console, transient=True) as progress:
        progress.add_task("Extracting bspatch.exe ...", total=None)
        bspatch_path, ok, _ = unwrap_bspatch_exe.unwrap(temp_dir + os.sep, verbose=False)
    if ok is False:
        raise RuntimeError("bspatch.exe checksum mismatch after extraction")
    return bspatch_path, temp_dir


def run_patch(input_file, output_file, patch_file, bspatch_path):
    """Run bspatch. Returns (success: bool, detail_message: str)."""
    cmd = [bspatch_path, input_file, output_file, patch_file]
    console.print(Rule("[bold]Running bspatch[/bold]"))
    console.print(f"[dim]$ {' '.join(cmd)}[/dim]\n")

    try:
        with console.status("[cyan]bspatch is applying the patch...", spinner="dots"):
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return False, "bspatch timed out after 10 minutes."
    except FileNotFoundError:
        return False, f"bspatch executable not found:\n{bspatch_path}"
    except OSError as e:
        return False, f"OS error launching bspatch:\n{e}"
    except Exception as e:
        return False, f"Unexpected error launching bspatch:\n{e}"

    if result.stdout.strip():
        console.print("[bold]stdout:[/bold]")
        console.print(result.stdout.rstrip(), style="dim")
    if result.stderr.strip():
        console.print("[bold yellow]stderr:[/bold yellow]")
        console.print(result.stderr.rstrip(), style="yellow")

    if result.returncode != 0:
        return False, f"bspatch exited with code {result.returncode}."
    if not os.path.isfile(output_file):
        return False, "bspatch reported success but no output file was created."
    try:
        if os.path.getsize(output_file) == 0:
            return False, "Output file is zero bytes — patch likely did not apply."
    except OSError as e:
        return False, f"Could not stat output file:\n{e}"
    return True, "Patch applied successfully."


def choose_separate_output(input_file):
    """For PATCH_IN_PLACE = False: pick '<name>_patched.exe', asking if it exists."""
    directory, filename = os.path.split(input_file)
    name, ext = os.path.splitext(filename)
    output_file = os.path.join(directory, f"{name}{OUTPUT_SUFFIX}{ext}")
    if not os.path.exists(output_file):
        return output_file

    alt = unique_path(output_file)
    console.print(f"[yellow]⚠ {os.path.basename(output_file)} already exists.[/yellow]")
    answer = console.input(f"[bold]\\[O]verwrite, \\[R]ename to {os.path.basename(alt)}, or \\[C]ancel? [/bold]").strip().lower()
    if answer in ("o", "overwrite"):
        return output_file
    if answer in ("r", "rename"):
        return alt
    return None


def print_banner():
    from rich import box
    from rich.align import Align
    from rich.console import Group
    from rich.text import Text

    art = """\
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣄⣠⣄⣄⣀⣀⣤⣠⣄⣀⣀⣤⣠⣄⣀⣀⣤⣠⣄⣀⣄⡀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢰⣿⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⠛⢻⣿⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⠻⢿⣿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⠿⣿⡿⠋⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢼⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣿⡇⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⣤⣾⣿⣿⠛⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢻⣿⣿⣶⡄⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⢠⣾⡿⠋⠁⠀⠀⣠⣤⣶⣶⣤⣄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⠙⠁⣀⡀⠀
⠀⠀⠀⠀⠀⠀⢠⣿⣏⣀⣤⣤⣤⣾⡿⠋⠉⠉⠉⢻⣿⡄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢻⣷⠀
⠀⠀⠀⠀⠀⠀⣼⣿⠛⠛⠛⠋⣽⣿⠀⣠⣄⠀⠀⠀⣿⣷⣄⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡈⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⠀⣿⡇⠀⠈⠋⠀⠀⠀⣿⡏⠛⠿⣷⣦⣄⣠⣤⣶⣶⣾⠿⠿⠿⠿⠿⣿⡇
⠀⠀⠀⠀⠀⠀⣿⣿⣶⣤⣄⣀⣿⡇⠀⠀⠀⠀⠀⢠⣿⣇⣠⣴⣾⠿⠟⠛⠉⣁⣀⣀⠀⠀⠀⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠈⠉⠛⢻⣿⢿⣷⣶⣶⣶⣿⢿⣿⠟⠛⠉⠀⠀⠀⣴⣿⠟⠛⠻⢿⣦⡀⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⢸⣿⠀⠀⠀⠀⠀⠀⢸⣿⠀⠀⠀⢀⣀⣸⣿⡁⠀⠀⠀⠀⢻⣷⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⢸⣿⠀⠺⡷⠀⠀⠀⢸⣿⠀⢠⣾⡿⠛⠛⠛⢿⣦⡀⠀⠀⢸⣿⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⢸⣿⡇⠀⢶⣦⠀⠀⢸⣿⣦⣿⠏⠀⠀⠀⠀⠈⣿⡇⠀⠀⢸⣿⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⠀⠛⠃⠀⠀⠁⠀⠀⢀⣿⡿⠃⢴⣦⠀⠀⠀⢠⣿⠇⠀⠀⢸⣿⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⠀⢠⣤⠀⠀⠀⠀⣴⣿⠟⠀⠀⠀⠁⠀⠀⣰⣿⠋⠀⠀⠀⢸⣿⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⠀⠸⣿⡄⢀⣴⣾⠟⠁⠀⠀⠀⠀⠀⢀⣾⣿⠁⠀⠀⠀⠀⢸⣿⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⠀⠀⠀⣿⣷⡿⠟⠁⠀⠀⠀⠀⠀⢀⣴⣿⣿⡧⢠⣶⠀⠀⠀⣿⡟⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⢀⣠⣿⡿⠟⠀⣀⡀⠀⠀⠀⠀⢀⣿⡿⢻⣿⠃⠘⠃⠀⠀⢀⣿⡇⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠀⣾⡟⠁⢰⣶⠌⠛⠃⠀⠀⣠⣾⡿⠋⢀⣾⡟⢠⣶⠄⠀⠀⣸⣿⠀⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⡇⠀⠸⣿⡇⠀⠀⠀⠀⠀⢀⣤⣾⠿⠋⠀⠀⣼⣿⠀⠀⠁⠀⠀⢠⣿⠇⠀⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⣿⣇⠀⠀⠻⣿⣦⣄⣠⣤⣾⡿⠛⠁⠀⠀⠀⠀⢹⣿⡀⠀⠀⠀⢀⣾⡟⠀⠀⠀⠀⣿⡇
⠀⠀⠀⠀⠀⠀⢹⣿⡀⠀⠀⠈⠉⠛⠛⠉⠁⠀⠀⠀⠀⠀⠀⠀⠀⠙⠿⣷⣶⣾⠿⠋⠀⠀⠀⠀⣰⣿⠃
⠀⠀⠀⠀⠀⠀⠈⠻⣷⣄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣴⣿⠏⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠈⠻⢿⣶⣶⣦⣤⣄⠀⢀⣤⣀⣀⣀⣀⣀⣀⣀⣠⣤⣤⣤⣤⣴⣶⣾⠿⠛⠁⠀⠀""".splitlines()

    def shade(a, b, t):
        return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(a, b))

    # Jar: first 4 rows are a gold lid, the rest fades light -> deep green
    jar = Text()
    for i, line in enumerate(art):
        if i < 4:
            color = shade((255, 224, 102), (196, 142, 0), i / 3)
        else:
            color = shade((168, 230, 98), (34, 120, 52), (i - 4) / (len(art) - 5))
        jar.append(line + ("\n" if i < len(art) - 1 else ""), style=color)

    # Title: left-to-right gradient
    name = "P I C K L E   P A T C H E R"
    title = Text()
    for i, ch in enumerate(name):
        title.append(ch, style="bold " + shade((190, 245, 110), (40, 170, 90), i / (len(name) - 1)))

    console.print(Panel.fit(
        Group(Align.center(title), "", Align.center(jar), "",
              Align.center("[dim]Apply a bsdiff patch to a binary file[/dim]")),
        box=box.ROUNDED,
        border_style="#4caf50",
        padding=(1, 4),
    ))


def print_summary(rows, status="success"):
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="bold", no_wrap=True)
    table.add_column(style="white", overflow="fold")
    for key, value in rows:
        table.add_row(key, value)
    style = "green" if status == "success" else "red"
    console.print(Panel(table, title=f"[bold {style}]{status.upper()}[/bold {style}]", border_style=style))


# ------------------------------------------------------------
# Main
# ------------------------------------------------------------
def main():
    print_banner()
    base_dir = app_dir()
    console.print(f"[dim]Working directory: {base_dir}[/dim]\n")

    temp_dir = None
    temp_output = None

    try:
        # 1. Auto-detect, or pick the binary + patch manually
        input_file, patch_file = offer_detected_pair(base_dir)

        if not input_file:
            console.print("[bold]Step 1[/bold] — Select the original binary")
            input_file = select_input_file(base_dir)
            if not input_file:
                console.print("[yellow]No file selected. Exiting.[/yellow]")
                return
        if not os.path.isfile(input_file):
            console.print(f"[red]Input file no longer exists:[/red] {input_file}")
            return
        console.print(f"  [green]✓[/green] binary: {input_file} [dim]({human_size(os.path.getsize(input_file))})[/dim]\n")

        if not patch_file:
            console.print("[bold]Step 2[/bold] — Select the patch file")
            patch_file = select_patch_file(base_dir)
            if not patch_file:
                console.print("[yellow]No patch selected. Exiting.[/yellow]")
                return
        if not os.path.isfile(patch_file):
            console.print(f"[red]Patch file no longer exists:[/red] {patch_file}")
            return
        if same_file(input_file, patch_file):
            console.print("[red]The binary and the patch are the same file.[/red]")
            return
        console.print(f"  [green]✓[/green] patch : {patch_file} [dim]({human_size(os.path.getsize(patch_file))})[/dim]\n")

        # 2. Look for earlier backups — the binary may already be patched
        backups = existing_backups(input_file)
        if backups and PATCH_IN_PLACE:
            identical = [b for b in backups if files_identical(b, input_file)]
            console.print(f"[yellow]⚠ Found existing backup(s) of this binary:[/yellow]")
            for b in backups:
                console.print(f"    {os.path.basename(b)}")
            if not identical:
                console.print("[yellow]  The binary differs from its backup, so it may already be patched. "
                              "Patching it again will usually fail or produce a broken file.[/yellow]")
                if not ask_yes_no("Continue anyway?", default=False):
                    console.print("[yellow]Cancelled.[/yellow]")
                    return
            console.print()

        # 3. Decide where the patched file goes
        console.print("[bold]Step 3[/bold] — Prepare output")
        if PATCH_IN_PLACE:
            final_output = input_file
            directory = os.path.dirname(input_file)
            fd, temp_output = tempfile.mkstemp(prefix=".picklePatcher_", suffix=".tmp", dir=directory)
            os.close(fd)
            console.print(f"  → patched file will replace [cyan]{os.path.basename(input_file)}[/cyan] "
                          f"(original backed up first)\n")
        else:
            final_output = choose_separate_output(input_file)
            if not final_output:
                console.print("[yellow]Cancelled by user.[/yellow]")
                return
            temp_output = None
            console.print(f"  → {final_output}\n")

        # 4. Extract bspatch.exe into a private temp folder
        console.print("[bold]Step 4[/bold] — Extract patcher tool")
        try:
            bspatch_path, temp_dir = extract_bspatch()
        except Exception as e:
            console.print(f"[red]✗ Failed to prepare bspatch:[/red] {e}")
            console.print(traceback.format_exc(limit=3), style="dim red")
            return
        console.print("  [green]✓[/green] bspatch.exe ready [dim](checksum verified)[/dim]\n")

        # 5. Run bspatch (into the temp file when patching in place)
        console.print("[bold]Step 5[/bold] — Apply patch")
        success, detail = run_patch(input_file, temp_output or final_output, patch_file, bspatch_path)
        if not success:
            console.print()
            console.print(Panel(detail, title="[bold red]PATCH FAILED[/bold red]", border_style="red"))
            print_summary([("Input   ", input_file), ("Patch   ", patch_file),
                           ("Result  ", "original left unchanged")], status="failed")
            return

        if not PATCH_IN_PLACE:
            print_summary([("Input   ", input_file), ("Patch   ", patch_file),
                           ("Output  ", final_output),
                           ("Size    ", human_size(os.path.getsize(final_output)))])
            return

        # 6. Back up the original, then swap the patched file in
        backup_path = unique_backup_path(input_file)
        try:
            shutil.copy2(input_file, backup_path)
        except OSError as e:
            console.print(Panel(f"Could not create the backup, so the original was NOT replaced.\n\n{e}",
                                title="[bold red]BACKUP FAILED[/bold red]", border_style="red"))
            return

        try:
            os.replace(temp_output, input_file)
            temp_output = None
            rows = [("Patched ", input_file),
                    ("Backup  ", backup_path),
                    ("Patch   ", patch_file),
                    ("Size    ", human_size(os.path.getsize(input_file)))]
            console.print()
            print_summary(rows)
        except OSError as e:
            # Usually the exe is running or locked. Keep the patched copy beside it.
            directory, filename = os.path.split(input_file)
            name, ext = os.path.splitext(filename)
            fallback = unique_path(os.path.join(directory, f"{name}{OUTPUT_SUFFIX}{ext}"))
            try:
                os.replace(temp_output, fallback)
                temp_output = None
                saved = fallback
            except OSError:
                saved = "(could not be saved)"
            remove_quietly(backup_path)   # original wasn't replaced, so this backup is redundant
            console.print(Panel(
                f"Couldn't replace {filename} — is it running or open somewhere?\n{e}\n\n"
                f"The original is unchanged. The patched copy was saved as:\n{saved}",
                title="[bold yellow]PATCHED, NOT REPLACED[/bold yellow]", border_style="yellow"))

    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user.[/yellow]")
    except Exception as e:
        console.print(Panel(
            f"{e}\n\n{traceback.format_exc(limit=5)}",
            title="[bold red]UNEXPECTED ERROR[/bold red]",
            border_style="red",
        ))
    finally:
        # Always clean up the temp output and the extracted bspatch.exe
        remove_quietly(temp_output)
        if temp_dir:
            console.print("\n[dim]Cleaning up extracted tools...[/dim]", end=" ")
            shutil.rmtree(temp_dir, ignore_errors=True)
            console.print("[green]done[/green]")

        # Keep console open so the user can read the output
        console.print("\n[bold cyan]Press Enter to exit...[/bold cyan]", end="")
        try:
            input()
        except (KeyboardInterrupt, EOFError):
            pass


if __name__ == "__main__":
    main()