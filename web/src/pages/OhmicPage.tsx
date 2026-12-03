import { useMemo, useState } from 'react'
import { Button, Card, CardBody, Input, Page, PageHeader, Switch, confirm, toast } from 'oink-ui'

import { api, errText } from '../api'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps } from '../types'

export default function OhmicPage({
  state,
  busy,
  sortedObjects,
  stacks,
  setStack,
  setStatus,
  setStatusError,
}: SharedPageProps) {
  const [prefix, setPrefix] = useState('OhmicLoss_')
  const [save, setSave] = useState(true)

  const copperSet = useMemo(() => new Set(state?.scan?.copper || []), [state?.scan?.copper])
  const stack = stacks.ohmic

  const onRun = async () => {
    if (stack.length === 0) return
    const ok = await confirm({
      title: '确认执行 Ohmic Loss 积分',
      description: `将在当前设计对 ${stack.length} 个实体批量建立 ${prefix}<实体> 场计算器体损耗积分表达式。`,
      confirmText: '执行',
    })
    if (!ok) return
    try {
      await api.post('/api/ohmic', { objects: stack, prefix, save })
      setStatus(`正在执行 Ohmic Loss 积分（${stack.length} 个实体）…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  return (
    <Page size="full">
      <PageHeader
        title="Ohmic Loss 积分"
        description="批量为入栈实体在场计算器中创建 OhmicLoss 体损耗积分表达式，供「损耗柱状图」与报表直接读取。"
      />

      <Card>
        <CardBody>
          <div className="pg-col" style={{ gap: 12 }}>
            <StackPanel
              leftTitle="候选实体"
              rightTitle="已入栈（待积分）"
              candidates={sortedObjects}
              copperSet={copperSet}
              stack={stack}
              onChange={(next) => setStack('ohmic', next)}
            />
            <div className="toolbar">
              <span className="toolbar__label">变量名前缀</span>
              <Input
                size="sm"
                value={prefix}
                onChange={setPrefix}
                style={{ width: 160 }}
              />
              <span className="mp-switch">
                <Switch checked={save} onChange={setSave} />
                完成后保存工程
              </span>
              <span className="toolbar__grow" />
              <Button size="sm" variant="accent" disabled={busy || stack.length === 0} onClick={onRun}>
                执行 Ohmic Loss 积分 ({stack.length})
              </Button>
            </div>
          </div>
        </CardBody>
      </Card>
    </Page>
  )
}
