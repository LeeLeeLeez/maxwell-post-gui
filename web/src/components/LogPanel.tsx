import { useEffect, useRef } from 'react'
import { Button, Card, CardBody, CardHeader, Icon, toast } from 'oink-ui'

import { api } from '../api'
import type { LogEntry } from '../types'

export default function LogPanel({
  logs,
  onCleared,
}: {
  logs: LogEntry[]
  onCleared: () => void
}) {
  const ref = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    const el = ref.current
    if (el) el.scrollTop = el.scrollHeight
  }, [logs.length])

  const onCopy = async () => {
    try {
      const txt = logs.map((l) => `[${l.ts}] ${l.text}`).join('\n')
      await navigator.clipboard.writeText(txt)
      toast.success('日志已复制')
    } catch {
      toast.danger('复制失败')
    }
  }

  const onClear = async () => {
    await api.post('/api/logs/clear')
    onCleared()
  }

  return (
    <Card>
      <CardHeader
        title={`实时执行日志（${logs.length} 条）`}
        actions={
          <div className="toolbar__group">
            <Button size="sm" variant="ghost" leading={<Icon name="copy" size={14} />} onClick={onCopy}>
              复制日志
            </Button>
            <Button size="sm" variant="ghost" leading={<Icon name="trash" size={14} />} onClick={onClear}>
              清空
            </Button>
          </div>
        }
      />
      <CardBody>
        <div className="log" ref={ref}>
          {logs.length === 0 ? (
            <span style={{ color: 'var(--ok-text-3)' }}>（暂无日志输出）</span>
          ) : (
            logs.map((l) => (
              <div key={l.id} className={`log-line${l.level ? ` log-line--${l.level}` : ''}`}>
                <span className="log-line__ts">{l.ts}</span>
                <span className="log-line__text">{l.text}</span>
              </div>
            ))
          )}
        </div>
      </CardBody>
    </Card>
  )
}
