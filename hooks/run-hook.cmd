: << 'CMDBLOCK'
@echo off
REM git-coord hook launcher, one file for every OS. cmd.exe runs this batch half; sh and bash skip it
REM (":" is a no-op there) and run the half below. Usage: run-hook.cmd <hook mode>
setlocal
set "COORD=%~dp0..\skills\git-coord\coord.py"
if defined COPILOT_PROJECT_DIR (cd /d "%COPILOT_PROJECT_DIR%" 2>nul) else if defined GEMINI_PROJECT_DIR (cd /d "%GEMINI_PROJECT_DIR%" 2>nul) else if defined CLAUDE_PROJECT_DIR (cd /d "%CLAUDE_PROJECT_DIR%" 2>nul)
REM Not a git-coord repo: exit before starting Python. Edit checks always run (the file may be in another repo).
set "HASCOORD="
if /i "%~1"=="edit-hook" set "HASCOORD=1"
if /i "%~1"=="hook" if /i "%~3"=="pre" set "HASCOORD=1"
if not defined HASCOORD for /f %%R in ('git for-each-ref --count^=1 --format^=x "refs/remotes/*/coord" refs/heads/coord 2^>nul') do set "HASCOORD=1"
if not defined HASCOORD for /f "delims=" %%T in ('git rev-parse --show-toplevel 2^>nul') do if exist "%%T/.coord" set "HASCOORD=1"
if not defined HASCOORD exit /b 0
REM No labels or goto: cmd's label search is unreliable in files with LF line endings, which the sh half needs.
REM The py launcher is a real Python; "python3" on Windows is usually the Microsoft Store stub.
set "PYL="
where py >nul 2>nul
if not errorlevel 1 py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>nul
if not errorlevel 1 set "PYL=1"
if defined PYL py -3 "%COORD%" %*
if defined PYL exit /b %ERRORLEVEL%
set "PY="
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PY if /i not "%%~dpP"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" set "PY=%%P"
REM No Python: do nothing rather than break every tool call. coord.py doctor explains.
if not defined PY exit /b 0
"%PY%" "%COORD%" %*
exit /b %ERRORLEVEL%
CMDBLOCK

# sh / bash half (macOS, Linux, Git Bash on Windows). Claude Code may start hooks with an empty PATH, so
# known locations are tried too, and the Python found is cached per user (not in /tmp, which others can write).
case "$0" in
  */*|*\\*) DIR="${0%[/\\]*}" ;;
  *) DIR="." ;;
esac
COORD="$DIR/../skills/git-coord/coord.py"
# git-coord runs git, so an empty PATH needs the usual places put back.
command -v git >/dev/null 2>&1 || PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin${PATH:+:$PATH}"
export PATH
# Copilot and Gemini run a plugin's hooks from the plugin's folder: start in the project they report instead.
for d in "$COPILOT_PROJECT_DIR" "$GEMINI_PROJECT_DIR" "$CLAUDE_PROJECT_DIR"; do
  if [ -n "$d" ] && [ -d "$d" ]; then cd "$d" 2>/dev/null && break; fi
done
# Not a git-coord repo: exit before starting Python, so every other repo pays a few ms. Edit checks always run,
# since the file edited may be in another repo than the session's.
if [ "$1" != "edit-hook" ] && [ "$1 $3" != "hook pre" ] && [ -z "$(git for-each-ref --count=1 --format=x 'refs/remotes/*/coord' refs/heads/coord 2>/dev/null)" ]; then
  top=$(git rev-parse --show-toplevel 2>/dev/null)
  if [ -z "$top" ] || [ ! -d "$top/.coord" ]; then exit 0; fi
fi
# After a tool call or a prompt: if nothing changed since the last check (same coord branch, under a minute ago)
# and it wasn't a shell command (which may have changed files), there is nothing to say: skip Python.
PAYLOAD=""
case "$1 $3" in
  "tool-hook "*|"prompt-hook "*|"hook post"|"hook prompt")
    PAYLOAD=$(cat)
    case "$PAYLOAD" in
      *ash*|*hell*|*exec*|*xecute*|*push*) ;;
      *)
        q=$(git rev-parse --git-path coord-quiet 2>/dev/null)
        if [ -n "$q" ] && [ -f "$q" ] && [ -n "$(find "$q" -mmin -1 2>/dev/null)" ] &&
           [ "$(cut -d' ' -f1 "$q")" = "$(git for-each-ref --count=1 --format='%(objectname)' 'refs/remotes/*/coord' refs/heads/coord 2>/dev/null)" ]; then
          exit 0
        fi ;;
    esac ;;
esac
CACHE="${HOME:-.}/.cache/git-coord/python"
PY=""
[ -f "$CACHE" ] && read -r PY < "$CACHE"
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  PY=""
  for c in python3 python /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    p=$(command -v "$c" 2>/dev/null) || continue
    case "$p" in *WindowsApps*) continue ;; esac  # the Microsoft Store stub
    if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then PY="$p"; break; fi
  done
  if [ -z "$PY" ] && command -v py >/dev/null 2>&1; then
    PY=$(py -3 -c 'import sys; print(sys.executable)' 2>/dev/null)
  fi
  if [ -z "$PY" ]; then
    echo "git-coord: no Python 3.9+ found. Install it from python.org, then restart Claude Code." >&2
    exit 0
  fi
  mkdir -p "${CACHE%/*}" 2>/dev/null && printf '%s\n' "$PY" > "$CACHE" 2>/dev/null
fi
if [ -n "$PAYLOAD" ]; then printf '%s' "$PAYLOAD" | "$PY" "$COORD" "$@"; exit $?; fi
exec "$PY" "$COORD" "$@"
