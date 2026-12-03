#!/usr/bin/env bash
# P2a 回退第 7 项：旧代码（P0）验证——只在隔离目录、隔离 HOME 里调 P0 的生成与预检函数，绝不跑 P0 的 CLI
# （Codex P2a 代码 r1 B4：P0 的 publish.py main 在 --output 之后仍无条件同步 ~/docs-site 并推送）。
# 用法：bash p2a_p0_verify.sh <有 P0 历史的 GMIA 克隆（Kg）> <P0 SHA> <articles.jsonl 的副本路径>
# 不写 A、不写 C、不写 GMIA 检出：P0 用 git archive 导出到临时目录，数据用调用方给的副本，HOME 指到临时目录。
# Codex r3 B4：脚本自己在前后各取一次 A 与 C 的独立快照（p2a_handover_checks.py snapshot：HEAD、分支、index、
# 工作树逐文件 sha256、status、B、C 两页四件），任何一项不同或读不出 → 退出 5，不给成功证据。
set -u
KG="$1"; P0="$2"; DATA="$3"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)" || { echo "mktemp 失败"; exit 1; }
trap 'rm -rf "$TMP"' EXIT
python3 "$HERE/p2a_handover_checks.py" snapshot --out "$TMP/before.json" > /dev/null
rc=$?
if [[ $rc -ne 0 ]]; then echo "取前快照失败（rc=$rc）"; exit 1; fi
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
cd / || exit 1
if [[ -n "${PUBLISH_SH_TEST_ROOT:-}" && -n "${P2A_P0_VERIFY_TEST_BETWEEN:-}" ]]; then
  bash -c "$P2A_P0_VERIFY_TEST_BETWEEN"     # 只在测试模式：模拟验证期间 A/C 被改
fi
python3 "$HERE/p2a_handover_checks.py" snapshot --out "$TMP/after.json" > /dev/null
src=$?
python3 "$HERE/p2a_handover_checks.py" snapshot-compare "$TMP/before.json" "$TMP/after.json"
crc=$?
if [[ $src -ne 0 || $crc -ne 0 ]]; then echo "A 或 C 在验证前后不一致（或快照读不出）：不能作为旧代码验证通过的证据"; exit 5; fi
if [[ $rc -eq 4 ]]; then echo "P0 业务预检不过：不能作为旧代码验证通过的证据"; exit 4; fi
if [[ $rc -ne 0 ]]; then echo "P0 生成或预检出错（rc=$rc）"; exit 1; fi
echo "前后快照一致（A 的 HEAD、分支、index、工作树逐文件、status、B 与 C 两页四件）"
echo "P0 生成与预检完成（只调函数，没跑 CLI，没碰 docs-site）"
exit 0
