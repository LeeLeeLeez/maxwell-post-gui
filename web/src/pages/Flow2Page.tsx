import { useEffect, useMemo, useState } from 'react'
import {
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  Input,
  Page,
  PageHeader,
  Select,
  Table,
  toast,
} from 'oink-ui'
import type { TableColumn } from 'oink-ui'

import { api, errText } from '../api'
import type { SharedPageProps } from '../types'

interface DesignRow {
  key: string
  project: string
  design: string
  soltype: string
  designtype: string
}

const SEP = ' / '

export default function Flow2Page({
  state,
  busy,
  setStatus,
  setStatusError,
  refreshState,
}: SharedPageProps) {
  const [pickedOrig, setPickedOrig] = useState<{ project: string; design: string } | null>(null)
  const flow = state?.flow
  const [keepVia, setKeepVia] = useState(flow?.keep_via || '')

  useEffect(() => {
    setKeepVia(flow?.keep_via || '')
  }, [flow?.keep_via])

  const rows: DesignRow[] = useMemo(() => {
    const out: DesignRow[] = []
    for (const p of flow?.projects || []) {
      const pname = p.project || p.name || ''
      for (const d of p.designs || []) {
        out.push({
          key: `${pname}${SEP}${d.name}`,
          project: pname,
          design: d.name,
          soltype: d.soltype || '-',
          designtype: d.designtype || '-',
        })
      }
    }
    return out
  }, [flow?.projects])

  const srcVal = flow?.src_project && flow?.src_design ? `${flow.src_project}${SEP}${flow.src_design}` : ''
  const tgtVal = flow?.tgt_project && flow?.tgt_design ? `${flow.tgt_project}${SEP}${flow.tgt_design}` : ''

  const options = useMemo(() => {
    const list = rows.map((r) => ({ value: r.key, label: r.key }))
    const seen = new Set(list.map((o) => o.value))
    for (const extra of [srcVal, tgtVal]) {
      if (extra && !seen.has(extra)) {
        list.push({ value: extra, label: extra })
        seen.add(extra)
      }
    }
    return list
  }, [rows, srcVal, tgtVal])

  const splitKey = (val: string): [string, string] => {
    const i = val.indexOf(SEP)
    return i >= 0 ? [val.slice(0, i), val.slice(i + SEP.length)] : ['', '']
  }

  const onSetCombo = async (kind: 'src' | 'tgt', val: string) => {
    const [p, d] = splitKey(val)
    try {
      await api.post(
        '/api/flow/set',
        kind === 'src'
          ? { src_project: p, src_design: d }
          : { tgt_project: p, tgt_design: d },
      )
      await refreshState()
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const saveKeepVia = async (val: string) => {
    const trimmed = val.trim()
    if (trimmed === (flow?.keep_via || '')) return
    try {
      await api.post('/api/flow/set', { keep_via: trimmed })
      await refreshState()
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const remind = (msg: string) => {
    setStatusError(msg)
    toast.warning(msg)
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

  const onCopy = () => {
    if (!pickedOrig) {
      remind('请先完成前置流程「③ 读取设计列表」，并在上方表格中点击对应设计的「选为待复制目标」后再执行「④ 复制设计」。')
      return
    }
    runStep(
      '/api/flow/copy',
      { project: pickedOrig.project, design: pickedOrig.design },
      '复制目标设计',
    )
  }

  const onClean = () => {
    if (!flow?.tgt_project || !flow?.tgt_design) {
      remind('缺少「目标设计」：请先完成前置流程「③ 读取设计列表」并在上方「目标设计」下拉框中选择（或先执行「④ 复制设计」）。')
      return
    }
    runStep(
      '/api/flow/clean',
      { project: flow.tgt_project, design: flow.tgt_design },
      '读取选中并清理',
    )
  }

  const onXfer = () => {
    const hasSrc = !!(flow?.src_project && flow?.src_design)
    const hasTgt = !!(flow?.tgt_project && flow?.tgt_design)
    if (!hasSrc && !hasTgt) {
      remind('缺少「绕组设计（源）」和「目标设计」：请先完成前置流程「① 绕组设计选择」与「③ 读取设计列表」，在上方下拉框中选好源设计与目标设计（或先执行「④ 复制设计」）。')
      return
    }
    if (!hasSrc) {
      remind('缺少「绕组设计（源）」：请先完成前置流程「① 绕组设计选择」，或在上方「绕组设计（源）」下拉框中选择。')
      return
    }
    if (!hasTgt) {
      remind('缺少「目标设计」：请先完成前置流程「③ 读取设计列表」并在上方「目标设计」下拉框中选择（或先执行「④ 复制设计」）。')
      return
    }
    runStep(
      '/api/flow/xfer',
      {
        src_project: flow.src_project,
        src_design: flow.src_design,
        project: flow.tgt_project,
        design: flow.tgt_design,
      },
      '复制绕组铜',
    )
  }

  const onRot = () => {
    if (!flow?.tgt_project || !flow?.tgt_design) {
      remind('缺少「目标设计」：请先完成前置流程「③ 读取设计列表」并在上方「目标设计」下拉框中选择（或先执行「④ 复制设计」）。')
      return
    }
    runStep(
      '/api/flow/rot',
      {
        project: flow.tgt_project,
        design: flow.tgt_design,
        keep: keepVia.trim(),
      },
      '旋转 -90°',
    )
  }

  const onAlign = () => {
    if (!flow?.tgt_project || !flow?.tgt_design) {
      remind('缺少「目标设计」：请先完成前置流程「③ 读取设计列表」并在上方「目标设计」下拉框中选择（或先执行「④ 复制设计」）。')
      return
    }
    const kv = keepVia.trim()
    if (!kv) {
      remind('缺少「目标定位孔」：请先完成前置流程「⑤ 读取选中并清理」自动获取，或在上方「目标定位孔」输入框手动填写目标定位孔对象名后再执行「⑧ 对齐」。')
      return
    }
    runStep(
      '/api/flow/align',
      {
        project: flow.tgt_project,
        design: flow.tgt_design,
        keep: kv,
      },
      '对齐定位孔',
    )
  }

  const onCoreAlign = () => {
    if (!flow?.tgt_project || !flow?.tgt_design) {
      remind('缺少「目标设计」：请先完成前置流程「③ 读取设计列表」并在上方「目标设计」下拉框中选择（或先执行「④ 复制设计」）。')
      return
    }
    runStep(
      '/api/flow/corealign',
      {
        project: flow.tgt_project,
        design: flow.tgt_design,
        keep: keepVia.trim() || 'auto',
      },
      '对齐其余磁芯',
    )
  }

  const steps = flow?.steps || {}
  const stepMsgClass = (tag: string) => {
    const st = steps[tag]
    if (!st) return 'flow-step__msg'
    return `flow-step__msg ${st.ok ? 'flow-step__msg--ok' : 'flow-step__msg--err'}`
  }

  const columns: TableColumn<DesignRow>[] = [
    { key: 'project', header: '工程', render: (r) => <span className="mp-mono">{r.project}</span> },
    { key: 'design', header: '设计', render: (r) => <span className="mp-mono">{r.design}</span> },
    { key: 'soltype', header: '求解类型', render: (r) => r.soltype },
    { key: 'designtype', header: '类型', render: (r) => r.designtype },
    {
      key: 'pick',
      header: '操作',
      render: (r) => {
        const isSel = pickedOrig?.project === r.project && pickedOrig?.design === r.design
        return (
          <Button
            size="sm"
            variant={isSel ? 'primary' : 'soft'}
            onClick={() => setPickedOrig({ project: r.project, design: r.design })}
          >
            {isSel ? '已选待复制' : '选为待复制目标'}
          </Button>
        )
      },
    },
  ]

  return (
    <Page size="full">
      <PageHeader
        title="PCB 绕组导入 · ② 目标设计 / 对齐"
        description="复制含磁芯的目标设计、清理旧铜并保留定位孔、跨设计迁移 PCB 绕组铜、旋转 -90°、对齐定位孔与其余 7 组磁芯。"
      />

      <div className="pg-col">
        <Card>
          <CardHeader
            title="③ 读取设计列表，选出「目标设计」（含磁芯）"
            actions={
              <Button
                size="sm"
                variant="accent"
                loading={busy}
                onClick={() => runStep('/api/flow/projlist', { tag: 'flowlist' }, '读取设计列表')}
              >
                读取设计列表
              </Button>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <div className="toolbar">
                <span className="toolbar__label">绕组设计（源）</span>
                <Select
                  size="sm"
                  value={srcVal}
                  placeholder="选择绕组源设计…"
                  options={options}
                  onChange={(v) => onSetCombo('src', v)}
                />
                <span className="toolbar__split" />
                <span className="toolbar__label">目标设计（复制件）</span>
                <Select
                  size="sm"
                  value={tgtVal}
                  placeholder="选择或先执行④复制设计…"
                  options={options}
                  onChange={(v) => onSetCombo('tgt', v)}
                />
                <span className="toolbar__split" />
                <span className="toolbar__label">目标定位孔</span>
                <Input
                  size="sm"
                  value={keepVia}
                  onChange={setKeepVia}
                  onBlur={() => saveKeepVia(keepVia)}
                  placeholder="由⑤获取，也可手填"
                  style={{ width: 170 }}
                />
              </div>

              {rows.length === 0 ? (
                <EmptyState
                  title="尚未读取设计列表"
                  description="点击右上角「读取设计列表」，然后选中含磁芯的原始设计以执行④复制设计。"
                />
              ) : (
                <Table columns={columns} data={rows} rowKey={(r) => r.key} />
              )}
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="流水线操作步骤（④ → ⑨ · 各步骤可独立运行）" />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">④</span>
                  <div>
                    <div className="flow-step__title">复制目标设计（自动加时间戳后缀）</div>
                    <div className={stepMsgClass('flowcopy')}>
                      {steps.flowcopy?.msg ||
                        (pickedOrig
                          ? `待复制：${pickedOrig.project} / ${pickedOrig.design}`
                          : '请先在上方表格中点「选为待复制目标」。')}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="accent"
                    disabled={busy}
                    onClick={onCopy}
                  >
                    复制设计
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑤</span>
                  <div>
                    <div className="flow-step__title">
                      在 AEDT 里选中「目标设计的定位孔」→ 读取，保留它、删除其余全部 copper
                    </div>
                    <div className={stepMsgClass('flowclean')}>
                      {steps.flowclean?.msg || '可独立运行；在上方确定目标设计并在 AEDT 中选中目标定位孔即可。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="soft"
                    disabled={busy}
                    onClick={onClean}
                  >
                    读取选中并清理
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑥</span>
                  <div>
                    <div className="flow-step__title">把「绕组设计（源）」里的全部 copper 复制到目标设计</div>
                    <div className={stepMsgClass('flowxfer')}>
                      {steps.flowxfer?.msg || '预计耗时约 40 s，可独立运行；请确认上方源设计与目标设计。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="soft"
                    disabled={busy}
                    onClick={onXfer}
                  >
                    复制绕组铜
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑦</span>
                  <div>
                    <div className="flow-step__title">把复制来的 copper 绕 Z 轴旋转 -90°</div>
                    <div className={stepMsgClass('flowrot')}>
                      {steps.flowrot?.msg ||
                        (keepVia.trim()
                          ? `将自动排除目标定位孔「${keepVia.trim()}」。`
                          : '可独立运行；若填有「目标定位孔」则自动排除，否则旋转目标设计内全部 copper。')}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="soft"
                    disabled={busy}
                    onClick={onRot}
                  >
                    旋转 -90°
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑧</span>
                  <div>
                    <div className="flow-step__title">
                      在 AEDT 里选中「绕组侧的定位孔」→ 平移到目标定位孔上
                    </div>
                    <div className={stepMsgClass('flowalign')}>
                      {steps.flowalign?.msg ||
                        (keepVia.trim()
                          ? `目标定位孔：${keepVia.trim()}，请在 AEDT 中选中绕组侧定位孔后点击对齐。`
                          : '可独立运行；由⑤自动记录或上方手填「目标定位孔」后，在 AEDT 选中绕组侧定位孔即可对齐。')}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="soft"
                    disabled={busy}
                    onClick={onAlign}
                  >
                    对齐
                  </Button>
                </div>
              </div>

              <div className="flow-step">
                <div className="flow-step__left">
                  <span className="flow-step__num">⑨</span>
                  <div>
                    <div className="flow-step__title">
                      以第 1 组定位孔与磁芯相对位置为基准，对齐或自动复制其余各组磁芯
                    </div>
                    <div className={stepMsgClass('flowcorealign')}>
                      {steps.flowcorealign?.msg ||
                        '可独立运行；若设计中仅有第 1 组磁芯将自动按其余定位孔复制，若已有全部磁芯则自动平移对齐。'}
                    </div>
                  </div>
                </div>
                <div className="flow-step__actions">
                  <Button
                    size="sm"
                    variant="accent"
                    disabled={busy}
                    onClick={onCoreAlign}
                  >
                    复制 / 对齐其余磁芯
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
