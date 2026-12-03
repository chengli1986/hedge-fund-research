#!/usr/bin/env bash
# P2a 回退第 7 项：旧代码（P0）验证——只在隔离目录、隔离 HOME 里调 P0 的生成与预检函数，绝不跑 P0 的 CLI
# （Codex P2a 代码 r1 B4：P0 的 publish.py main 在 --output 之后仍无条件同步 ~/docs-site 并推送）。
# 用法：bash p2a_p0_verify.sh <有 P0 历史的 GMIA 克隆（Kg）> <P0 SHA> <articles.jsonl 的副本路径>
# 不写 A、不写 C、不写 GMIA 检出：P0 用 git archive 导出到临时目录，数据用调用方给的副本，HOME 指到临时目录。
# 调用方在前后各核一次 A 的 HEAD、status、ls-remote origin main 与 C 两页 sha256（清单第 2 节第 7 项）。
set -u
KG="$1"; P0="$2"; DATA="$3"
TMP="$(mktemp -d)" || { echo "mktemp 失败"; exit 1; }
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/p0/data" "$TMP/home"
git -C "$KG" archive "$P0" > "$TMP/p0.tar"
rc=$?
if [[ $rc -ne 0 ]]; then echo "导出 P0 失败（rc=$rc）"; exit 1; fi
tar -x -C "$TMP/p0" -f "$TMP/p0.tar"
rc=$?
if [[ $rc -ne 0 ]]; then echo "解包 P0 失败（rc=$rc）"; exit 1; fi
cp "$DATA" "$TMP/p0/data/articles.jsonl"
rc=$?
if [[ $rc -ne 0 ]]; then echo "复制数据失败（rc=$rc）"; exit 1; fi
cd "$TMP/p0" || exit 1
HOME="$TMP/home" python3 -I -c '
import sys
sys.path.insert(0, ".")
import publish
arts = publish.load_articles()
page = publish.generate_html(arts)
problems = publish._precheck(page, arts)
print(f"P0 页面 {len(page)} 字符；预检问题 {len(problems)} 条")
for p in problems[:20]:
    print("  -", p)
sys.exit(4 if problems else 0)
'
rc=$?
if [[ $rc -eq 4 ]]; then echo "P0 业务预检不过：不能作为旧代码验证通过的证据"; exit 4; fi
if [[ $rc -ne 0 ]]; then echo "P0 生成或预检出错（rc=$rc）"; exit 1; fi
echo "P0 生成与预检完成（只调函数，没跑 CLI，没碰 docs-site）"
exit 0
