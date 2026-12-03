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
  Select,
  toast,
} from 'oink-ui'

import { api, errText } from '../api'
import type { SharedPageProps } from '../types'

const SEP = ' / '

export default function Flow3Page({
  state,
  busy,
  setStatus,
  setStatusError,
  refreshState,
}: SharedPageProps) {
  const [offset, setOffset] = useState('auto')
  const flow = state?.flow
  const steps = flow?.steps || {}

  const tgtVal = flow?.tgt_project && flow?.tgt_design ? `${flow.tgt_project}${SEP}${flow.tgt_design}` : ''

  const options = useMemo(() => {
    const out: { value: string; label: string }[] = []
    const seen = new Set<string>()
    for (const p of flow?.projects || []) {
      const pname = p.project || p.name || ''
      for (const d of p.designs || []) {
        const k = `${pname}${SEP}${d.name}`
        if (!seen.has(k)) {
          out.push({ value: k, label: k })
          seen.add(k)
        }
      }
    }
    if (tgtVal && !seen.has(tgtVal)) {
      out.push({ value: tgtVal, label: tgtVal })
    }
    return out
  }, [flow?.projects, tgtVal])

  const onPickTgt = async (val: string) => {
    const i = val.indexOf(SEP)
    const p = i >= 0 ? val.slice(0, i) : ''
    const d = i >= 0 ? val.slice(i + SEP.length) : ''
    try {
      await api.post('/api/flow/set', { tgt_project: p, tgt_design: d })
      await refreshState()
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const runStep = async (endpoint: string, payload: Record<string, any>, label: string) => {
    try {
      await api.post(endpoint, payload)
      setStatus(`正在执行：${label}…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const msgCls = (tag: string) => {
    const st = steps[tag]
    if (!st) return 'flow-step__msg'
    return `flow-step__msg ${st.ok ? 'flow-step__msg--ok' : 'flow-step__msg--err'}`
  }

  const targetPayload = {
    project: flow?.tgt_project || '',
    design: flow?.tgt_design || '',
  }
  const hasTgt = !!(targetPayload.project && targetPayload.design)

  const runWithTarget = (endpoint: string, payload: Record<string, any>, label: string) => {
    if (!hasTgt) {
      const msg =
        '缺少「目标设计」：请先点击本页右上角「读取设计列表」并在「当前目标」下拉框中选择目标设计（或先在第②页完成「④ 复制设计」）。'
      setStatusError(msg)
      toast.warning(msg)
      return
    }
    runStep(endpoint, payload, label)
  }

  return (
    <Page size="full">
      <PageHeader
        title="PCB 绕组导入 · ③ 副边与原边激励"
        description="清理 SGND 铜体、按体积批量查找副边并自动在 135° 倒角开 section 与归组端子，以及原边双绕组一键激励全流程。"
      />

      <div className="pg-col">
        <Card>
          <CardHeader
            title="目标设计"
            actions={
              <Button
                size="sm"
                variant="accent"
                loading={busy}
                onClick={() => runStep('/api/flow/projlist', { tag: 'flow3list' }, '读取设计列表')}
              >
                读取设计列表
              </Button>
            }
          />
          <CardBody>
            <div className="toolbar">
              <span className="toolbar__label">当前目标</span>
              <Select
                size="sm"
                value={tgtVal}
                placeholder="请先读取列表或沿用②页目标…"
                options={options}
                onChange={onPickTgt}
              />
              <Badge tone={hasTgt ? 'success' : 'neutral'} variant="soft">
                {hasTgt ? tgtVal : '未确定目标设计'}
              </Badge>
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="激励自动构建步骤（⑨ → ⑫ · 各步骤可独立运行）" />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑨</span>
                  <div>
                    <div className="flow-step__title">删除当前设计中所有以 SGND 为前缀的 copper 实体</div>
                    <div className={msgCls('flowsgnd')}>
                      {steps.flowsgnd?.msg || '可独立运行；按前缀 SGND 批量清理不参与激励的接地铜。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="soft"
                    disabled={busy}
                    onClick={() => runWithTarget('/api/flow/sgnd', targetPayload, '删除 SGND 铜')}
                  >
                    删除 SGND 铜
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑩</span>
                  <div>
                    <div className="flow-step__title">
                      在 AEDT 里选中一个「副边」实体 → 按体积找同类 → 在 135° 倒角处开 section
                    </div>
                    <div className="toolbar" style={{ marginTop: 8 }}>
                      <span className="toolbar__label">切割偏移 (mm)</span>
                      <Input
                        size="sm"
                        value={offset}
                        onChange={setOffset}
                        style={{ width: 110 }}
                      />
                      <span className="hint">
                        auto = 自动找 135° 倒角；若参照体已有 &lt;名&gt;_Section1 则沿用其位置
                      </span>
                    </div>
                    <div className={msgCls('flowsection')}>
                      {steps.flowsection?.msg || steps.flowfind?.msg || '可独立运行；建议先点「预览同类体积」确认数量。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => runWithTarget('/api/flow/find', targetPayload, '预览同类体积')}
                  >
                    预览同类体积
                  </Button>
                  <Button
                    size="sm"
                    variant="accent"
                    disabled={busy}
                    onClick={() =>
                      runWithTarget(
                        '/api/flow/section',
                        { ...targetPayload, offset: offset.trim() || 'auto' },
                        '按体积开 section',
                      )
                    }
                  >
                    按体积开 section
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑪</span>
                  <div>
                    <div className="flow-step__title">
                      给每片 section 加 Coil Terminal（Number of Conductor = 1），按 X 正负归入
                      WindingSec_A / WindingSec_B
                    </div>
                    <div className={msgCls('flowct')}>
                      {steps.flowct?.msg || '可独立运行；若设计中尚无 section，请先执行「⑩ 按体积开 section」。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="soft"
                    disabled={busy}
                    onClick={() => runWithTarget('/api/flow/ct', targetPayload, '加端子并归组')}
                  >
                    加端子并归组
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑫</span>
                  <div>
                    <div className="flow-step__title">
                      原边激励全流程：在 AEDT 里选中 2 个「原边绕组实体」→ 一键完成 split / 顶面
                      sweep / subtract / separate / 材质 / 半高 XY section / Coil Terminal / 按 X 归入
                      WindingPri_A、WindingPri_B
                    </div>
                    <div className={msgCls('priall')}>
                      {steps.priall?.msg || '可独立运行；在 AEDT 中选中 2 个原边实体后一键执行。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="accent"
                    disabled={busy}
                    onClick={() => runWithTarget('/api/flow/priall', targetPayload, '原边全流程')}
                  >
                    对选中的两个原边实体执行全流程
                  </Button>
                </div>
              </div>
            </div>
          </CardBody>
        </Card>
      </div>
    </Page>
  )
}
