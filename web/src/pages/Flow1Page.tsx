import { useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  Page,
  PageHeader,
  Switch,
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
  active: boolean
}

export default function Flow1Page({
  state,
  busy,
  setStatus,
  setStatusError,
  refreshState,
}: SharedPageProps) {
  const [picked, setPicked] = useState<{ project: string; design: string } | null>(null)
  const [saveAfter, setSaveAfter] = useState(true)

  const flow = state?.flow
  const rows: DesignRow[] = []
  for (const p of flow?.projects || []) {
    const pname = p.project || p.name || ''
    for (const d of p.designs || []) {
      rows.push({
        key: `${pname}::${d.name}`,
        project: pname,
        design: d.name,
        soltype: d.soltype || '-',
        designtype: d.designtype || '-',
        active: !!d.active,
      })
    }
  }

  const onLoadList = async () => {
    try {
      await api.post('/api/flow/projlist', { tag: 'projlist' })
      setStatus('正在读取 AEDT 已打开工程列表…')
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onConfirmSrc = async (row: DesignRow) => {
    setPicked({ project: row.project, design: row.design })
    try {
      await api.post('/api/flow/set', { src_project: row.project, src_design: row.design })
      toast.success(`已确认绕组设计（源）：${row.project} / ${row.design}`)
      await refreshState()
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const onMatFlow = async () => {
    const p = flow?.src_project || picked?.project || ''
    const d = flow?.src_design || picked?.design || ''
    if (!p || !d) {
      const msg =
        '缺少「绕组设计（源）」：请先完成前置流程「① 选择 PCB 绕组源设计」（先点「读取打开的工程」，再在表格中点击对应设计的「设为绕组源」）。'
      setStatusError(msg)
      toast.warning(msg)
      return
    }
    try {
      await api.post('/api/flow/matflow', { project: p, design: d, save: saveAfter })
      setStatus('正在执行材质往返（copper → air → copper）…')
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const matStep = flow?.steps?.matflow

  const columns: TableColumn<DesignRow>[] = [
    { key: 'project', header: '工程', render: (r) => <span className="mp-mono">{r.project}</span> },
    {
      key: 'design',
      header: '设计',
      render: (r) => (
        <span className="mp-mono">
          {r.design}{' '}
          {r.active && (
            <Badge tone="accent" variant="soft">
              当前激活
            </Badge>
          )}
        </span>
      ),
    },
    { key: 'soltype', header: '求解类型', render: (r) => r.soltype },
    { key: 'designtype', header: '设计类型', render: (r) => r.designtype },
    {
      key: 'action',
      header: '操作',
      render: (r) => {
        const isSel = flow?.src_project === r.project && flow?.src_design === r.design
        return (
          <Button
            size="sm"
            variant={isSel ? 'primary' : 'soft'}
            onClick={() => onConfirmSrc(r)}
          >
            {isSel ? '已设为源设计' : '设为绕组源'}
          </Button>
        )
      },
    },
  ]

  return (
    <Page size="full">
      <PageHeader
        title="PCB 绕组导入 · ① 绕组设计选择"
        description="读取 AEDT 当前打开的全部工程与设计，选出 PCB 绕组源设计，并执行铜体材质往返刷新。"
      />

      <div className="pg-col">
        <Card>
          <CardHeader
            title="① 选择 PCB 绕组源设计"
            actions={
              <Button size="sm" variant="accent" loading={busy} onClick={onLoadList}>
                读取打开的工程
              </Button>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <div className="toolbar">
                <span className="toolbar__label">当前已确认的绕组源：</span>
                <Badge tone={flow?.src_design ? 'success' : 'neutral'} variant="soft">
                  {flow?.src_design ? `${flow.src_project} / ${flow.src_design}` : '未选择'}
                </Badge>
              </div>
              {rows.length === 0 ? (
                <EmptyState
                  title="尚未读取工程列表"
                  description="点击右上角「读取打开的工程」，列出当前 AEDT 会话中的全部工程与设计。"
                />
              ) : (
                <Table columns={columns} data={rows} rowKey={(r) => r.key} />
              )}
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="② 材质往返（copper → air → copper）" />
          <CardBody>
            <div className="flow-step">
              <div className="flow-step__left">
                <span className="flow-step__num">②</span>
                <div>
                  <div className="flow-step__title">
                    把源设计内全部 copper 实体统一先改 air 再改回 copper，确保材质引用标准化
                  </div>
                  <div
                    className={`flow-step__msg${
                      matStep ? (matStep.ok ? ' flow-step__msg--ok' : ' flow-step__msg--err') : ''
                    }`}
                  >
                    {matStep?.msg || '可独立运行；执行前需先在「①」中选定绕组源设计。'}
                  </div>
                </div>
              </div>
              <div className="flow-step__actions">
                <span className="mp-switch">
                  <Switch checked={saveAfter} onChange={setSaveAfter} />
                  完成后保存
                </span>
                <Button
                  size="sm"
                  variant="accent"
                  disabled={busy}
                  onClick={onMatFlow}
                >
                  执行材质往返
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>
      </div>
    </Page>
  )
}
