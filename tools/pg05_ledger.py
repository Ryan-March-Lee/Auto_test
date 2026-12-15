"""Read PG-05 progress, unresolved rows and a compact single-step work set."""

import argparse
from collections import Counter
from pathlib import Path
import re


DOCS = Path(__file__).resolve().parents[1] / 'docs'
PLAN = 'PG-05双前端共享内核与Widgets退役执行计划'
STATES = ('open', 'fixed', 'closed', 'escalated')
STEP = re.compile(r'^### ([B-H]\d+[a-z]?) ', re.M)


def progress(plan: str) -> dict[str, bool]:
    boxes = re.findall(r'^- \[([ xX])\] \*\*([B-H]\d+[a-z]?)\*\* ', plan, re.M)
    states = {step: mark != ' ' for mark, step in boxes}
    if not states or len(states) != len(boxes) or list(states) != STEP.findall(plan):
        raise ValueError('步骤标题与复选框不匹配')
    return states


def debts(text: str) -> dict[str, tuple[str, str]]:
    table = text.split('## 偏差台账\n', 1)[1].split('\n## ', 1)[0]
    rows = [line for line in table.splitlines() if line.startswith('|')]
    header = [field.strip() for field in rows[0].strip('|').split('|')]
    column = header.index('状态')
    result = {}
    for line in rows[2:]:
        cells = [item.strip().strip('`*') for item in re.split(r'(?<!\\)\|', line.strip('|'))]
        if len(cells) != len(header) or not cells[0] or cells[column] not in STATES:
            raise ValueError(f'无效偏差行: {line}')
        result[cells[0]] = cells[column], line  # latest revision wins, as in stats
    return result


def context(plan: str, phase: str, step: str) -> str:
    start = plan.index(f'### {step} ')
    section = re.split(r'^(?:##|\*\*阶段 )', plan[start + 4:], maxsplit=1, flags=re.M)[0]
    summary = [line for line in phase.splitlines() if line.startswith((
        '### ', '- 状态：', '- 判定：', '- 剩余事项：', '- 验证缺口：',
    ))]
    return '### ' + section.strip() + '\n\n' + '\n'.join(summary)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('stats', 'open', 'context'))
    parser.add_argument('step', nargs='?')
    args = parser.parse_args()
    plan = (DOCS / f'{PLAN}.md').read_text(encoding='utf-8')
    ledger = (DOCS / f'{PLAN}-执行记录.md').read_text(encoding='utf-8')
    states = progress(plan)
    entries = debts(ledger)
    counts = Counter(status for status, _ in entries.values())
    if args.command == 'context':
        if args.step not in states:
            parser.error('context 需要计划中的步骤编号')
        path = DOCS / 'pg05' / 'ledger' / f'{args.step[0]}.md'
        print(context(plan, path.read_text(encoding='utf-8'), args.step))
    elif args.step:
        parser.error('只有 context 接受步骤编号')
    if args.command != 'open':
        print(f'进度={sum(states.values())}/{len(states)} 偏差={len(entries)}',
              *(f'{key}={counts[key]}' for key in STATES))
    if args.command != 'stats':
        for status, line in entries.values():
            if status == 'open':
                print(line)
        print(ledger.split('## 待核实\n', 1)[1].strip())


if __name__ == '__main__':
    main()
