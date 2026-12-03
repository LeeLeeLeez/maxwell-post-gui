import { useMemo, useState } from 'react'
import { Badge, Button, Icon, Input, Select, Switch } from 'oink-ui'

export interface StackPanelProps {
  leftTitle: string
  rightTitle: string
  candidates: string[]
  copperSet?: Set<string>
  showCopperToggle?: boolean
  defaultCopperOnly?: boolean
  prefixOptions?: string[]
  metaMap?: Record<string, string>
  stack: string[]
  onChange: (next: string[]) => void
  onPushHook?: (added: string[]) => void
}

export default function StackPanel({
  leftTitle,
  rightTitle,
  candidates,
  copperSet,
  showCopperToggle = true,
  defaultCopperOnly = true,
  prefixOptions,
  metaMap,
  stack,
  onChange,
  onPushHook,
}: StackPanelProps) {
  const [query, setQuery] = useState('')
  const [prefix, setPrefix] = useState('')
  const [copperOnly, setCopperOnly] = useState(showCopperToggle && defaultCopperOnly)
  const [leftSel, setLeftSel] = useState<Set<string>>(new Set())
  const [rightSel, setRightSel] = useState<Set<string>>(new Set())
  const [lastLeftIdx, setLastLeftIdx] = useState<number | null>(null)
  const [lastRightIdx, setLastRightIdx] = useState<number | null>(null)

  const stackSet = useMemo(() => new Set(stack), [stack])

  const filteredLeft = useMemo(() => {
    const q = query.trim().toLowerCase()
    return candidates.filter((item) => {
      if (stackSet.has(item)) return false
      if (copperOnly && copperSet && copperSet.size > 0 && !copperSet.has(item)) return false
      if (prefix && !item.startsWith(prefix)) return false
      if (q && !item.toLowerCase().includes(q)) return false
      return true
    })
  }, [candidates, stackSet, copperOnly, copperSet, prefix, query])

  const toggleSelect = (
    list: string[],
    idx: number,
    item: string,
    sel: Set<string>,
    setSel: (s: Set<string>) => void,
    lastIdx: number | null,
    setLastIdx: (n: number | null) => void,
    e: React.MouseEvent,
  ) => {
    const next = new Set(sel)
    if (e.shiftKey && lastIdx !== null) {
      const lo = Math.min(lastIdx, idx)
      const hi = Math.max(lastIdx, idx)
      for (let i = lo; i <= hi; i++) next.add(list[i])
    } else if (e.ctrlKey || e.metaKey) {
      if (next.has(item)) next.delete(item)
      else next.add(item)
    } else {
      if (next.size === 1 && next.has(item)) next.clear()
      else {
        next.clear()
        next.add(item)
      }
    }
    setSel(next)
    setLastIdx(idx)
  }

  const pushItems = (items: string[]) => {
    const add = items.filter((x) => !stackSet.has(x))
    if (add.length === 0) return
    onChange([...stack, ...add])
    setLeftSel(new Set())
    onPushHook?.(add)
  }

  const popItems = (items: Set<string>) => {
    if (items.size === 0) return
    onChange(stack.filter((x) => !items.has(x)))
    setRightSel(new Set())
  }

  const moveRight = (dir: -1 | 1) => {
    if (rightSel.size === 0) return
    const next = [...stack]
    if (dir === -1) {
      for (let i = 1; i < next.length; i++) {
        if (rightSel.has(next[i]) && !rightSel.has(next[i - 1])) {
          ;[next[i - 1], next[i]] = [next[i], next[i - 1]]
        }
      }
    } else {
      for (let i = next.length - 2; i >= 0; i--) {
        if (rightSel.has(next[i]) && !rightSel.has(next[i + 1])) {
          ;[next[i + 1], next[i]] = [next[i], next[i + 1]]
        }
      }
    }
    onChange(next)
  }

  return (
    <div className="stack-grid">
      {/* 左侧候选池 */}
      <div className="stack-pane">
        <div className="stack-pane__head">
          <span className="stack-pane__title">{leftTitle}</span>
          <Badge tone="neutral" variant="soft">
            {filteredLeft.length} / {candidates.length}
          </Badge>
        </div>
        <div className="toolbar">
          <Input
            size="sm"
            value={query}
            onChange={setQuery}
            placeholder="关键词筛选（支持双击入栈 / Shift 连选）…"
            style={{ flex: '1 1 160px' }}
          />
          {prefixOptions && prefixOptions.length > 0 && (
            <Select
              size="sm"
              value={prefix}
              onChange={(v) => setPrefix(v)}
              options={[
                { value: '', label: '全部前缀' },
                ...prefixOptions.map((p) => ({ value: p, label: p })),
              ]}
            />
          )}
          {showCopperToggle && (
            <span className="mp-switch">
              <Switch checked={copperOnly} onChange={setCopperOnly} />
              仅 copper
            </span>
          )}
        </div>
        <div className="stack-list">
          {filteredLeft.length === 0 && (
            <span className="hint" style={{ padding: '16px 10px', textAlign: 'center' }}>
              {candidates.length === 0 ? '暂无候选，请先点击「扫描当前设计」' : '无匹配项'}
            </span>
          )}
          {filteredLeft.map((item, idx) => (
            <div
              key={item}
              className={`stack-item${leftSel.has(item) ? ' stack-item--sel' : ''}`}
              onClick={(e) =>
                toggleSelect(filteredLeft, idx, item, leftSel, setLeftSel, lastLeftIdx, setLastLeftIdx, e)
              }
              onDoubleClick={() => pushItems([item])}
            >
              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {item}
              </span>
              {metaMap?.[item] && <span className="stack-item__meta">{metaMap[item]}</span>}
            </div>
          ))}
        </div>
      </div>

      {/* 中间操作按钮 */}
      <div className="stack-mid">
        <Button
          size="sm"
          variant="soft"
          disabled={leftSel.size === 0}
          onClick={() => pushItems(filteredLeft.filter((x) => leftSel.has(x)))}
          title="将选中项入栈"
        >
          入栈 »
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={filteredLeft.length === 0}
          onClick={() => pushItems(filteredLeft)}
          title="将当前筛选的全部项入栈"
        >
          全部入栈
        </Button>
        <Button
          size="sm"
          variant="soft"
          disabled={rightSel.size === 0}
          onClick={() => popItems(rightSel)}
          title="将右侧选中项出栈"
        >
          « 出栈
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={stack.length === 0}
          onClick={() => {
            onChange([])
            setRightSel(new Set())
          }}
        >
          清空栈
        </Button>
      </div>

      {/* 右侧已入栈 */}
      <div className="stack-pane">
        <div className="stack-pane__head">
          <span className="stack-pane__title">{rightTitle}</span>
          <div className="toolbar__group">
            <Button
              size="sm"
              variant="ghost"
              disabled={rightSel.size === 0}
              onClick={() => moveRight(-1)}
              title="上移"
            >
              <Icon name="arrow-up" size={14} />
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={rightSel.size === 0}
              onClick={() => moveRight(1)}
              title="下移"
            >
              <Icon name="arrow-down" size={14} />
            </Button>
            <Badge tone={stack.length > 0 ? 'accent' : 'neutral'} variant="soft">
              已选 {stack.length}
            </Badge>
          </div>
        </div>
        <div className="stack-list" style={{ height: 312 }}>
          {stack.length === 0 && (
            <span className="hint" style={{ padding: '16px 10px', textAlign: 'center' }}>
              双击左侧条目或点「入栈 »」加入待处理队列
            </span>
          )}
          {stack.map((item, idx) => (
            <div
              key={item}
              className={`stack-item${rightSel.has(item) ? ' stack-item--sel' : ''}`}
              onClick={(e) =>
                toggleSelect(stack, idx, item, rightSel, setRightSel, lastRightIdx, setLastRightIdx, e)
              }
              onDoubleClick={() => popItems(new Set([item]))}
            >
              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {idx + 1}. {item}
              </span>
              {metaMap?.[item] && <span className="stack-item__meta">{metaMap[item]}</span>}
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
