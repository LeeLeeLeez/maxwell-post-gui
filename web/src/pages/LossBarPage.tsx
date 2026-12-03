import { useEffect, useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  Page,
  PageHeader,
  Select,
  Switch,
  confirm,
  toast,
} from 'oink-ui'

import { api, errText } from '../api'
import BarChartPanel from '../components/BarChartPanel'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps } from '../types'

export default function LossBarPage({
  state,
  busy,
  sortedObjects,
  stacks,
  setStack,
  setStatus,
  setStatusError,
}: SharedPageProps) {
  const [save, setSave] = useState(true)
  const [pointIdx, setPointIdx] = useState<string>('0')
  const [chart, setChart] = useState<{
    labels: string[]
    values: number[]
    subtitle: string
  } | null>(null)

  const copperSet = useMemo(() => new Set(state?.scan?.copper || []), [state?.scan?.copper])
  const barCache = state?.bar_cache
  const stack = stacks.barloss

  useEffect(() => {
    if (barCache?.points?.length) {
      setPointIdx('0')
    }
  }, [barCache?.report, barCache?.points?.length])

  const onRefreshAll = async () => {
    const ok = await confirm({
      title: '生成 / 刷新损耗总报表',
      description: `将从 AEDT 一次性读取全部 OhmicLoss_* 表达式并缓存到内存（后续入栈出图零 AEDT 交互）。`,
      confirmText: '开始读取',
    })
    if (!ok) return
    try {
      await api.post('/api/barloss-all', { save })
      setStatus('正在生成/刷新损耗总报表…')
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onPlotFromCache = () => {
    if (!barCache?.ready) {
      toast.danger('请先点击「生成/刷新总报表」建立缓存')
      return
    }
    if (stack.length === 0) {
      toast.danger('请先将待对比实体入栈')
      return
    }
    const idx = parseInt(pointIdx, 10)
    const hasPoints = barCache.points && barCache.points.length > 0 && Number.isFinite(idx)
    const labels: string[] = []
    const values: number[] = []
    const missing: string[] = []

    for (const obj of stack) {
      let val: number | null | undefined = undefined
      if (hasPoints && barCache.series && obj in barCache.series) {
        val = barCache.series[obj]?.[idx]
      } else if (obj in barCache.pool) {
        val = barCache.pool[obj]
      }
      if (val === null || val === undefined || Number.isNaN(val)) {
        missing.push(obj)
      } else {
        labels.push(obj)
        values.push(Math.abs(Number(val)))
      }
    }

    if (labels.length === 0) {
      toast.danger('入栈实体在总报表缓存中均无有效损耗值，请确认已建立 OhmicLoss_<实体> 表达式。')
      return
    }
    if (missing.length > 0) {
      toast.warning(`有 ${missing.length} 个实体缺失损耗数据已跳过：${missing.slice(0, 5).join(', ')}`)
    }
    const ptText = hasPoints ? ` · 求解点 ${barCache.points[idx]}` : ''
    setChart({
      labels,
      values,
      subtitle: `${barCache.project} / ${barCache.design} · 总报表 ${barCache.report || '-'}${ptText}`,
    })
    toast.success(`已从缓存生成 ${labels.length} 根柱状图（零 AEDT 交互）`)
  }

  const cacheCount = Object.keys(barCache?.pool || {}).length

  return (
    <Page size="full">
      <PageHeader
        title="损耗柱状图"
        description="第一步：一键生成/刷新总报表缓存全部 OhmicLoss_*；第二步：任意勾选实体入栈，毫秒级从缓存出图与导出。"
      />

      <div className="pg-col">
        <Card>
          <CardBody>
            <div className="pg-col" style={{ gap: 12 }}>
              <div className="toolbar">
                <Button size="sm" variant="accent" disabled={busy} onClick={onRefreshAll}>
                  ① 生成/刷新总报表
                </Button>
                <span className="mp-switch">
                  <Switch checked={save} onChange={setSave} />
                  保存工程
                </span>
                <span className="toolbar__split" />
                <Badge tone={barCache?.ready ? 'success' : 'neutral'} variant="soft">
                  {barCache?.ready ? `缓存就绪 · ${cacheCount} 项` : '缓存未读取'}
                </Badge>
                {barCache?.points && barCache.points.length > 0 && (
                  <>
                    <span className="toolbar__label">求解点</span>
                    <Select
                      size="sm"
                      value={pointIdx}
                      onChange={setPointIdx}
                      options={barCache.points.map((pt, i) => ({ value: String(i), label: pt }))}
                    />
                  </>
                )}
                <span className="toolbar__grow" />
                <Button
                  size="sm"
                  variant="primary"
                  disabled={!barCache?.ready || stack.length === 0}
                  onClick={onPlotFromCache}
                >
                  ② 从缓存生成柱状图 ({stack.length})
                </Button>
              </div>

              <StackPanel
                leftTitle="候选实体"
                rightTitle="已入栈（待对比损耗）"
                candidates={sortedObjects}
                copperSet={copperSet}
                stack={stack}
                onChange={(next) => setStack('barloss', next)}
              />
            </div>
          </CardBody>
        </Card>

        {chart && (
          <BarChartPanel
            title="Ohmic Loss 损耗对比"
            subtitle={chart.subtitle}
            unit="W"
            labels={chart.labels}
            values={chart.values}
            defaultFilename="ohmic_loss_bar.png"
          />
        )}
      </div>
    </Page>
  )
}
