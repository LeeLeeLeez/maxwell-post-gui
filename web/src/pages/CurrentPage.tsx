import { useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  Input,
  Page,
  PageHeader,
  Segmented,
  Switch,
  confirm,
  toast,
} from 'oink-ui'

import { api, errText } from '../api'
import BarChartPanel from '../components/BarChartPanel'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps } from '../types'

export default function CurrentPage({
  state,
  busy,
  sortedObjects,
  stacks,
  setStack,
  setStatus,
  setStatusError,
}: SharedPageProps) {
  const [plane, setPlane] = useState('YZ')
  const [report, setReport] = useState('')
  const [save, setSave] = useState(true)
  const [backup, setBackup] = useState(true)
  const [metric, setMetric] = useState<'rms' | 'peak'>('rms')

  const copperSet = useMemo(() => new Set(state?.scan?.copper || []), [state?.scan?.copper])
  const stack = stacks.current
  const curBar = state?.cur_bar

  const onRunIvsPhase = async () => {
    if (stack.length === 0) return
    const rep =
      report.trim() ||
      (stack.length === 1
        ? `I_sec_${stack[0]}_vs_Phase`
        : `I_sec_${stack[0]}_etc${stack.length}_vs_Phase`)
    const spLabel = state?.solve_point?.label || '默认（未在总览页选择）'
    const ok = await confirm({
      title: '确认 — 电流积分 (IvsPhase)',
      description: `实体 ${stack.length} 个 · 剖切面 ${plane} · 报表 ${rep} · 求解点 ${spLabel}。流程：建 Non-model 剖面 → 场计算器电流积分 → Maxwell 报表 → 正弦拟合 → 指纹校验保存。`,
      confirmText: '开始执行',
    })
    if (!ok) return
    try {
      await api.post('/api/current', {
        objects: stack,
        plane,
        report: rep,
        save,
        backup,
      })
      setStatus(`正在执行电流积分（${stack.length} 个实体）…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onRunCurBar = async () => {
    if (stack.length === 0) return
    try {
      await api.post('/api/curbar', {
        objects: stack,
        plane,
        save,
        backup,
      })
      setStatus(`正在计算电流柱状图（${stack.length} 个实体，缺剖面将自动补建）…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  return (
    <Page size="full">
      <PageHeader
        title="电流积分"
        description="对入栈导体建立 Non-model 剖面并积分电流：支持生成 Maxwell 内建 I vs Phase 报表，或免报表快速计算 Irms / Ipeak 电流柱状图。"
      />

      <div className="pg-col">
        <Card>
          <CardBody>
            <div className="pg-col" style={{ gap: 12 }}>
              <StackPanel
                leftTitle="候选实体"
                rightTitle="已入栈（待剖面积分）"
                candidates={sortedObjects}
                copperSet={copperSet}
                stack={stack}
                onChange={(next) => setStack('current', next)}
              />

              <div className="toolbar">
                <span className="toolbar__label">剖切面</span>
                <Segmented
                  size="sm"
                  value={plane}
                  onChange={setPlane}
                  options={[
                    { value: 'YZ', label: 'YZ 面 (沿 X)' },
                    { value: 'ZX', label: 'ZX 面 (沿 Y)' },
                    { value: 'XY', label: 'XY 面 (沿 Z)' },
                  ]}
                />
                <span className="toolbar__split" />
                <span className="toolbar__label">报表名</span>
                <Input
                  size="sm"
                  value={report}
                  onChange={setReport}
                  placeholder="留空自动命名"
                  style={{ width: 220 }}
                />
                <span className="mp-switch">
                  <Switch checked={save} onChange={setSave} />
                  保存工程
                </span>
                <span className="mp-switch">
                  <Switch checked={backup} onChange={setBackup} />
                  保存前备份 .aedt
                </span>
              </div>

              <div className="toolbar">
                <span className="hint">
                  当前求解点：
                  <strong className="mp-mono" style={{ color: 'var(--ok-text)' }}>
                    {state?.solve_point?.label || '默认'}
                  </strong>
                </span>
                <span className="toolbar__grow" />
                <Button
                  size="sm"
                  variant="soft"
                  disabled={busy || stack.length === 0}
                  onClick={onRunIvsPhase}
                >
                  IvsPhase 图像报表 ({stack.length})
                </Button>
                <Button
                  size="sm"
                  variant="accent"
                  disabled={busy || stack.length === 0}
                  onClick={onRunCurBar}
                >
                  电流柱状图 Irms ({stack.length})
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>

        {curBar?.ready && curBar.labels.length > 0 && (
          <div className="pg-col" style={{ gap: 10 }}>
            {curBar.warnings?.length > 0 && (
              <Card>
                <CardBody>
                  <div className="pg-col" style={{ gap: 4 }}>
                    <Badge tone="warning" variant="soft">
                      方向自检告警（{curBar.warnings.length} 条）
                    </Badge>
                    {curBar.warnings.map((w, i) => (
                      <div key={i} className="hint" style={{ color: 'var(--ok-warning)' }}>
                        • {w}
                      </div>
                    ))}
                  </div>
                </CardBody>
              </Card>
            )}
            <div className="toolbar">
              <span className="toolbar__label">显示指标</span>
              <Segmented
                size="sm"
                value={metric}
                onChange={(v) => setMetric(v as 'rms' | 'peak')}
                options={[
                  { value: 'rms', label: '有效值 Irms (A)' },
                  { value: 'peak', label: '峰值 Ipeak (A)' },
                ]}
              />
            </div>
            <BarChartPanel
              title={metric === 'rms' ? '剖面电流有效值 Irms' : '剖面电流峰值 Ipeak'}
              subtitle={`${curBar.project} / ${curBar.design} · ${curBar.setup}`}
              unit="A"
              labels={curBar.labels}
              values={metric === 'rms' ? curBar.rms : curBar.peak}
              defaultFilename={`current_${metric}_bar.png`}
            />
          </div>
        )}
      </div>
    </Page>
  )
}
