#!/usr/bin/env bash
# Prepare and optionally publish the plcgate repository to GitHub.
#
#   ./scripts/publish.sh yourname            # prepare only
#   ./scripts/publish.sh yourname --push     # create the repo and push
#
# Requires git. Uses gh when it is installed and authenticated.
set -euo pipefail

USER_NAME="${1:-}"
REPO="${2:-plcgate}"
PUSH="${3:-}"

if [[ -z "$USER_NAME" ]]; then
  echo "usage: $0 <github-user> [repo] [--push]" >&2
  exit 2
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== rewriting OWNER placeholders =="
count=0
while IFS= read -r -d '' file; do
  if grep -q "github.com/OWNER/plcgate" "$file"; then
    sed -i.bak "s|github.com/OWNER/plcgate|github.com/${USER_NAME}/${REPO}|g" "$file"
    rm -f "$file.bak"
    echo "  ${file#"$ROOT"/}"
    count=$((count + 1))
  fi
done < <(find . -type f \( -name '*.md' -o -name '*.toml' -o -name '*.json' -o -name '*.yml' -o -name '*.yaml' \) \
  -not -path './.venv/*' -not -path './.git/*' -print0)
echo "  $count file(s) updated"

echo "== tests =="
python -m unittest discover -s tests
if command -v ruff >/dev/null 2>&1; then
  ruff check src tests
fi

echo "== git =="
if [[ ! -d .git ]]; then
  git init -b main
fi
[[ -n "$(git config user.name || true)" ]] || git config user.name "$USER_NAME"
[[ -n "$(git config user.email || true)" ]] || git config user.email "${USER_NAME}@users.noreply.github.com"

git add -A
if [[ -n "$(git status --porcelain)" ]]; then
  git commit -m "plcgate 0.1.0"
fi
if ! git tag --list v0.1.0 | grep -q .; then
  git tag -a v0.1.0 -m "plcgate 0.1.0"
fi

echo "Repository ready at $ROOT"

if [[ "$PUSH" != "--push" ]]; then
  echo "Not pushing. Then run:"
  echo "  gh repo create ${USER_NAME}/${REPO} --public --source . --remote origin --push"
  echo "  git push --tags"
  exit 0
fi

if command -v gh >/dev/null 2>&1; then
  gh auth status
  if ! git remote get-url origin >/dev/null 2>&1; then
    gh repo create "${USER_NAME}/${REPO}" --public --source . --remote origin --push
  else
    git push -u origin main
  fi
  git push --tags
else
  git remote get-url origin >/dev/null 2>&1 || \
    git remote add origin "https://github.com/${USER_NAME}/${REPO}.git"
  git push -u origin main
  git push --tags
fi

echo "Done: https://github.com/${USER_NAME}/${REPO}"
