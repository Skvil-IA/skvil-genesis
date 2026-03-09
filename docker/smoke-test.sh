#!/bin/bash
# Post-build smoke test — validates that the Docker image is compatible
# with skvil's runtime patches (entrypoint.sh).
# Run via: docker run --rm -v smoke-test.sh:/tmp/smoke-test.sh IMAGE bash /tmp/smoke-test.sh
set -euo pipefail

PASS=0
FAIL=0
WARN=0

pass() { echo "  PASS  $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL  $1"; FAIL=$((FAIL + 1)); }
warn() { echo "  WARN  $1"; WARN=$((WARN + 1)); }

echo "=== OpenClaw Smoke Test ==="
echo ""

# 1. openclaw CLI
echo "[1/6] openclaw CLI"
VER=$(openclaw --version 2>&1 || true)
if [ -n "$VER" ]; then
    pass "version: $VER"
else
    fail "openclaw --version returned nothing"
fi

# 2. mem0 plugin baked into image
echo "[2/6] mem0 plugin"
if [ -d /app/plugins/openclaw-mem0 ]; then
    pass "found at /app/plugins/openclaw-mem0/"
else
    fail "not found at /app/plugins/openclaw-mem0/"
fi

# 3. mem0 OSS module file exists at expected path
echo "[3/6] mem0 OSS module path"
mkdir -p /tmp/_smoketest/extensions
cp -r /app/plugins/openclaw-mem0 /tmp/_smoketest/extensions/openclaw-mem0 2>/dev/null || true
MEM0_JS="/tmp/_smoketest/extensions/openclaw-mem0/node_modules/mem0ai/dist/oss/index.mjs"
if [ -f "$MEM0_JS" ]; then
    pass "$MEM0_JS"
else
    fail "not found at expected path"
    # Try to find it elsewhere
    ALT=$(find /tmp/_smoketest -name "index.mjs" -path "*/oss/*" 2>/dev/null | head -3)
    if [ -n "$ALT" ]; then
        echo "         found alternatives:"
        echo "$ALT" | while read -r line; do echo "           $line"; done
    fi
fi

# 4. Patch target: "input: text(s)" lines
echo "[4/6] patch target: embedding input lines"
if [ -f "$MEM0_JS" ]; then
    INPUT_COUNT=$(grep -cE '^\s*input:\s*texts?\s*$' "$MEM0_JS" 2>/dev/null || echo "0")
    if [ "$INPUT_COUNT" -gt 0 ]; then
        pass "$INPUT_COUNT 'input: text(s)' lines found"
    else
        fail "no 'input: text(s)' lines — encoding_format patch will be no-op"
    fi
else
    warn "skipped (mem0 OSS module not found)"
fi

# 5. Patch target: "async embed(text)" function
echo "[5/6] patch target: embed function signature"
if [ -f "$MEM0_JS" ]; then
    EMBED_COUNT=$(grep -c 'async embed(text)' "$MEM0_JS" 2>/dev/null || echo "0")
    if [ "$EMBED_COUNT" -gt 0 ]; then
        pass "$EMBED_COUNT 'async embed(text)' signatures found"
    else
        fail "no 'async embed(text)' found — input coercion patch will be no-op"
    fi
else
    warn "skipped (mem0 OSS module not found)"
fi

# 6. Dry-run: apply patches and verify
echo "[6/6] dry-run patch application"
if [ -f "$MEM0_JS" ]; then
    PATCH_RESULT=$(MEM0_OSS_JS="$MEM0_JS" node -e '
const fs = require("fs");
const p = process.env.MEM0_OSS_JS;
let code = fs.readFileSync(p, "utf8");
let count = 0;
code = code.replace(/^(\s*input:\s*texts?\s*)$/gm, (match) => {
    count++;
    return match.trimEnd() + ",\n      encoding_format: \"float\"";
});
code = code.replace(/async embed\(text\)\s*\{/g, (match) => {
    count++;
    return match + "\n    if (text == null || (typeof text === \"string\" && !text.trim())) return new Array(this.embeddingDims || 768).fill(0);\n    if (typeof text !== \"string\") text = typeof text === \"object\" ? JSON.stringify(text) : String(text);";
});
fs.writeFileSync(p, code);
// Verify
const patched = fs.readFileSync(p, "utf8");
const hasFloat = patched.includes("encoding_format");
const hasCoerce = patched.includes("JSON.stringify(text)");
console.log(JSON.stringify({ count, hasFloat, hasCoerce }));
' 2>&1) || true

    if echo "$PATCH_RESULT" | node -e '
const d = JSON.parse(require("fs").readFileSync("/dev/stdin","utf8"));
if (d.count > 0 && d.hasFloat && d.hasCoerce) { process.exit(0); } else { process.exit(1); }
' 2>/dev/null; then
        PCOUNT=$(echo "$PATCH_RESULT" | node -e 'const d=JSON.parse(require("fs").readFileSync("/dev/stdin","utf8"));console.log(d.count)' 2>/dev/null || echo "?")
        pass "$PCOUNT patches applied and verified"
    else
        fail "patches did not apply correctly: $PATCH_RESULT"
    fi
else
    warn "skipped (mem0 OSS module not found)"
fi

# ── Summary ──
echo ""
echo "=== Results: $PASS passed, $FAIL failed, $WARN warnings ==="

if [ "$FAIL" -gt 0 ]; then
    echo ""
    echo "SMOKE TEST FAILED — runtime patches may not work with this version."
    echo "Consider rolling back to the previous version."
    exit 1
fi

if [ "$WARN" -gt 0 ]; then
    echo "Warnings present but no failures — proceed with caution."
fi

echo ""
echo "SMOKE TEST PASSED"
exit 0
