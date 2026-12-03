import { useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  Input,
  Page,
  PageHeader,
  Switch,
  Table,
  confirm,
  toast,
} from 'oink-ui'
import type { TableColumn } from 'oink-ui'

import { api, errText } from '../api'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps } from '../types'

interface TempRow {
  name: string
  temp: string
}

function fmtTemp(v: any): string {
  if (v === null || v === undefined || v === '') return '默认 (22 °C)'
  return String(v)
}

export default function TempPage({
  state,
  busy,
  sortedObjects,
  stacks,
  setStack,
  setStatus,
  setStatusError,
}: SharedPageProps) {
  const [tempVal, setTempVal] = useState('22')
  const [dep, setDep] = useState(true)
  const [feedback, setFeedback] = useState(false)
  const [save, setSave] = useState(true)

  const copperSet = useMemo(() => new Set(state?.scan?.copper || []), [state?.scan?.copper])
  const stack = stacks.temp
  const temps = state?.temps || {}

  const tempRows: TempRow[] = useMemo(() => {
    const keys = Object.keys(temps)
    return keys.map((k) => ({ name: k, temp: fmtTemp(temps[k]) }))
  }, [temps])

  const onRead = async () => {
    if (stack.length === 0) return
    try {
      await api.post('/api/temp/read', { objects: stack })
      setStatus(`正在读取 ${stack.length} 个实体的当前温度…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onAssign = async () => {
    if (stack.length === 0) return
    const tv = parseFloat(tempVal)
    if (!Number.isFinite(tv)) {
      toast.danger('请输入有效的摄氏温度数字')
      return
    }
    const ok = await confirm({
      title: '确认批量赋温度',
      description: `将对 ${stack.length} 个实体赋温度 ${tv} °C（温度依赖：${dep ? '开' : '关'}，热反馈：${feedback ? '开' : '关'}）。注意：修改温度属求解设置改动。`,
      confirmText: '确认赋值',
    })
    if (!ok) return
    try {
      await api.post('/api/temp/set', { objects: stack, temp: tv, dep, feedback, save })
      setStack('temp', [])
      setStatus(`正在对 ${stack.length} 个实体赋温度 ${tv} °C…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const columns: TableColumn<TempRow>[] = [
    { key: 'name', header: '实体名', render: (r) => <span className="mp-mono">{r.name}</span> },
    { key: 'temp', header: '当前温度', render: (r) => <span className="mp-num">{r.temp}</span> },
  ]

  return (
    <Page size="full">
      <PageHeader
        title="温度赋值"
        description="批量读取或设置导体对象温度（底层 oDesign.SetObjectTemperature，材料需带温度系数才会影响损耗）。"
      />

      <div className="pg-col">
        <Card>
          <CardBody>
            <div className="pg-col" style={{ gap: 12 }}>
              <StackPanel
                leftTitle="候选实体"
                rightTitle="已入栈（待读/赋温度）"
                candidates={sortedObjects}
                copperSet={copperSet}
                stack={stack}
                onChange={(next) => setStack('temp', next)}
              />

              <div className="toolbar">
                <span className="toolbar__label">温度 (°C)</span>
                <Input
                  size="sm"
                  value={tempVal}
                  onChange={setTempVal}
                  style={{ width: 92 }}
                />
                <span className="mp-switch">
                  <Switch checked={dep} onChange={setDep} />
                  包含温度依赖
                </span>
                <span className="mp-switch">
                  <Switch checked={feedback} onChange={setFeedback} />
                  启用热反馈
                </span>
                <span className="mp-switch">
                  <Switch checked={save} onChange={setSave} />
                  完成后保存工程
                </span>
                <span className="toolbar__grow" />
                <Button size="sm" variant="soft" disabled={busy || stack.length === 0} onClick={onRead}>
                  读取当前温度
                </Button>
                <Button size="sm" variant="accent" disabled={busy || stack.length === 0} onClick={onAssign}>
                  对入栈实体赋温度 ({stack.length})
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            title="已读取温度结果"
            actions={
              <Badge tone={tempRows.length ? 'success' : 'neutral'} variant="soft">
                {tempRows.length ? `${tempRows.length} 个实体` : '未读取'}
              </Badge>
            }
          />
          <CardBody>
            {tempRows.length === 0 ? (
              <span className="hint">将实体入栈后点击「读取当前温度」，结果将在此表格展示。</span>
            ) : (
              <Table columns={columns} data={tempRows} rowKey={(r) => r.name} />
            )}
          </CardBody>
        </Card>
      </div>
    </Page>
  )
}
