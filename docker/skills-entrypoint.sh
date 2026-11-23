
#!/bin/sh
set -eu

if [ "$#" -eq 0 ]; then
    echo "usage: docker run <image> <command>" >&2
    exit 64
fi

: "${SKILLS_REPO:?SKILLS_REPO is not set}"
: "${SKILLS_REF:?SKILLS_REF is not set}"
: "${SKILLS_DIR:?SKILLS_DIR is not set}"

if [ "$SKILLS_DIR" = "/" ] || [ -z "$SKILLS_DIR" ]; then
    echo "invalid SKILLS_DIR: $SKILLS_DIR" >&2
    exit 1
fi

# Marker is stored inside .git, so it does not dirty the working tree.
marker="$SKILLS_DIR/.git/skills-ref"

# Reuse the existing checkout when repository and ref match,
# HEAD is unchanged, and the working tree is clean.
if [ -d "$SKILLS_DIR/.git" ] && [ -f "$marker" ]; then
    expected=$(printf '%s\n%s' "$SKILLS_REPO" "$SKILLS_REF")
    actual=$(sed -n '1,2p' "$marker")
    expected_commit=$(sed -n '3p' "$marker")

    current_commit=$(git -C "$SKILLS_DIR" rev-parse HEAD 2>/dev/null || true)
    current_repo=$(git -C "$SKILLS_DIR" remote get-url origin 2>/dev/null || true)
    dirty=$(git -C "$SKILLS_DIR" status --porcelain 2>/dev/null || true)

    if [ "$actual" = "$expected" ] \
        && [ -n "$expected_commit" ] \
        && [ "$current_commit" = "$expected_commit" ] \
        && [ "$current_repo" = "$SKILLS_REPO" ] \
        && [ -z "$dirty" ]; then
        exec "$@"
    fi
fi

# Temporary checkout and backup are siblings of SKILLS_DIR.
tmp="${SKILLS_DIR}.tmp.$$"
backup="${SKILLS_DIR}.old.$$"

cleanup() {
    rm -rf "$tmp"

    # Restore the previous checkout if replacement failed.
    if [ -d "$backup" ] && [ ! -e "$SKILLS_DIR" ]; then
        mv "$backup" "$SKILLS_DIR"
    fi
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

mkdir -p "$(dirname "$SKILLS_DIR")"
rm -rf "$tmp" "$backup"

export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o StrictHostKeyChecking=accept-new}"

echo "Syncing skills: $SKILLS_REPO ($SKILLS_REF)"

# Clone using GitHub token when provided.
if [ -n "${GITHUB_TOKEN:-}" ]; then
    auth=$(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 | tr -d '\r\n')

    export GIT_CONFIG_COUNT=1
    export GIT_CONFIG_KEY_0=http.extraHeader
    export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $auth"

    git -c advice.detachedHead=false \
        clone --depth 1 --branch "$SKILLS_REF" \
        "$SKILLS_REPO" "$tmp"

    unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0
    unset auth
else
    git -c advice.detachedHead=false \
        clone --depth 1 --branch "$SKILLS_REF" \
        "$SKILLS_REPO" "$tmp"
fi

# Record the resolved commit for cache validation.
commit=$(git -C "$tmp" rev-parse HEAD)

printf '%s\n%s\n%s\n' \
    "$SKILLS_REPO" "$SKILLS_REF" "$commit" \
    > "$tmp/.git/skills-ref"

# Replace the old checkout only after the new one is ready.
if [ -e "$SKILLS_DIR" ]; then
    mv "$SKILLS_DIR" "$backup"
fi

mv "$tmp" "$SKILLS_DIR"
rm -rf "$backup"

trap - EXIT HUP INT TERM

echo "Skills ready: $SKILLS_REF ($commit)"

exec "$@"
