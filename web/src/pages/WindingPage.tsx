import { useMemo, useState } from 'react'
import {
  Button,
  Card,
  CardBody,
  CardHeader,
  Input,
  Page,
  PageHeader,
  Select,
  Switch,
  confirm,
  toast,
} from 'oink-ui'

import { api, errText } from '../api'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps } from '../types'

export default function WindingPage({ state, busy, setStatus, setStatusError }: SharedPageProps) {
  const [count, setCount] = useState('1')
  const [prefix, setPrefix] = useState('W')
  const [wtype, setWtype] = useState('current')
  const [val, setVal] = useState('')
  const [par, setPar] = useState('1')
  const [saveCreate, setSaveCreate] = useState(true)

  const [delStack, setDelStack] = useState<string[]>([])
  const [saveDel, setSaveDel] = useState(true)

  const windings = state?.scan?.windings || []

  const specs = useMemo(() => {
    const n = parseInt(count.trim(), 10)
    const p = parseInt(par.trim(), 10)
    const pre = prefix.trim()
    if (!Number.isFinite(n) || n < 1 || n > 500 || !pre) return null
    if (!Number.isFinite(p) || p < 1) return null
    const vStr = wtype === 'external' ? '0' : val.trim() || '0'
    const out: string[] = []
    for (let i = 1; i <= n; i++) {
      const nm = n === 1 ? pre : `${pre}${i}`
      out.push(`${nm}:${wtype}:${vStr}:${p}`)
    }
    return out
  }, [count, prefix, wtype, val, par])

  const previewText = useMemo(() => {
    if (!specs || specs.length === 0) return '（参数不合法，请检查数量/前缀/并联数）'
    const names = specs.map((s) => s.split(':')[0])
    const shown = names.slice(0, 8).join(', ') + (names.length > 8 ? ` … 共 ${names.length} 个` : '')
    return `${shown}  (${wtype}${wtype === 'external' ? '' : `, 值=${val.trim() || '0'}`}, 并联=${par})`
  }, [specs, wtype, val, par])

  const onCreate = async () => {
    if (!specs) {
      toast.danger('请检查创建参数')
      return
    }
    const ok = await confirm({
      title: '确认批量创建 Winding',
      description: `将在当前设计中创建 ${specs.length} 个 Winding：${previewText}`,
      confirmText: '创建',
    })
    if (!ok) return
    try {
      await api.post('/api/windings/create', { specs, save: saveCreate })
      setStatus(`正在批量创建 ${specs.length} 个 Winding…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onDelete = async () => {
    if (delStack.length === 0) return
    const ok = await confirm({
      title: '确认删除 Winding',
      description: `删除 ${delStack.length} 个 Winding 必定使已有仿真结果失效（预期行为），确认继续？`,
      confirmText: '确认删除',
    })
    if (!ok) return
    try {
      await api.post('/api/windings/delete', { names: delStack, save: saveDel })
      setDelStack([])
      setStatus(`正在删除 ${delStack.length} 个 Winding…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  return (
    <Page size="full">
      <PageHeader
        title="Winding 管理"
        description="批量创建与批量删除当前激活设计中的 Winding 激励组（注意：修改模型激励会使已有仿真结果失效）。"
      />

      <div className="pg-col">
        <Card>
          <CardHeader title="批量创建 Winding" />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <div className="toolbar">
                <span className="toolbar__label">数量</span>
                <Input size="sm" value={count} onChange={setCount} style={{ width: 82 }} />
                <span className="toolbar__label">前缀</span>
                <Input size="sm" value={prefix} onChange={setPrefix} style={{ width: 130 }} />
                <span className="toolbar__label">Type</span>
                <Select
                  size="sm"
                  value={wtype}
                  onChange={setWtype}
                  options={[
                    { value: 'current', label: 'current' },
                    { value: 'voltage', label: 'voltage' },
                    { value: 'external', label: 'external' },
                  ]}
                />
                {wtype !== 'external' && (
                  <>
                    <span className="toolbar__label">{wtype === 'voltage' ? '电压值' : '电流值'}</span>
                    <Input
                      size="sm"
                      value={val}
                      onChange={setVal}
                      placeholder={wtype === 'voltage' ? '例如 12V' : '例如 1A'}
                      style={{ width: 110 }}
                    />
                  </>
                )}
                <span className="toolbar__label">并联数</span>
                <Input size="sm" value={par} onChange={setPar} style={{ width: 76 }} />
              </div>

              <div className="hint">
                将创建：<span className="mp-mono" style={{ color: 'var(--ok-text)' }}>{previewText}</span>
              </div>

              <div className="toolbar">
                <span className="mp-switch">
                  <Switch checked={saveCreate} onChange={setSaveCreate} />
                  完成后保存工程
                </span>
                <span className="hint">底层 = oModule.AssignWindingGroup；Coil Terminal 稍后在 AEDT 绑定</span>
                <span className="toolbar__grow" />
                <Button size="sm" variant="accent" disabled={busy || !specs} onClick={onCreate}>
                  批量创建 Winding
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="批量删除 Winding（入栈后删除）" />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <StackPanel
                leftTitle="全部 Winding"
                rightTitle="待删除（已入栈）"
                candidates={windings}
                showCopperToggle={false}
                stack={delStack}
                onChange={setDelStack}
              />
              <div className="toolbar">
                <span className="mp-switch">
                  <Switch checked={saveDel} onChange={setSaveDel} />
                  删除后保存工程
                </span>
                <span className="hint">⚠ 删除 Winding 必定使已有结果失效（预期行为）</span>
                <span className="toolbar__grow" />
                <Button
                  size="sm"
                  variant="danger"
                  disabled={busy || delStack.length === 0}
                  onClick={onDelete}
                >
                  删除选中 Winding
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>
      </div>
    </Page>
  )
}
