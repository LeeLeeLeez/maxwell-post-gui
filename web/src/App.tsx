import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AppShell,
  Badge,
  Button,
  Card,
  CardBody,
  Confirmer,
  Icon,
  Nav,
  NavGroup,
  NavItem,
  OinkProvider,
  Toaster,
  confirm,
  toast,
  useOink,
} from 'oink-ui'

import { api, errText } from './api'
import LogPanel from './components/LogPanel'
import type {
  AppStateResp,
  LogEntry,
  SharedPageProps,
  StackTargetKey,
  StatusResp,
} from './types'

import CurrentPage from './pages/CurrentPage'
import Flow1Page from './pages/Flow1Page'
import Flow2Page from './pages/Flow2Page'
import Flow3Page from './pages/Flow3Page'
import JPlotPage from './pages/JPlotPage'
import LossBarPage from './pages/LossBarPage'
import MatrixPage from './pages/MatrixPage'
import OhmicPage from './pages/OhmicPage'
import OverviewPage from './pages/OverviewPage'
import TempPage from './pages/TempPage'
import VolumePage from './pages/VolumePage'
import WindingPage from './pages/WindingPage'

type IconName = React.ComponentProps<typeof Icon>['name']

interface NavDef {
  group: string
  items: { id: string; text: string; icon?: IconName }[]
}

const NAV: NavDef[] = [
  {
    group: '工作台',
    items: [{ id: 'overview', text: '总览 / 扫描', icon: 'home' }],
  },
  {
    group: 'PCB 绕组导入全流程',
    items: [
      { id: 'flow1', text: '① 绕组设计选择', icon: 'folder' },
      { id: 'flow2', text: '② 目标设计 / 对齐', icon: 'layout' },
      { id: 'flow3', text: '③ 副边激励', icon: 'zap' },
    ],
  },
  {
    group: '仿真模型处理',
    items: [{ id: 'winding', text: 'Winding 管理', icon: 'sliders' }],
  },
  {
    group: '仿真后处理',
    items: [
      { id: 'ohmic', text: 'Ohmic Loss 积分', icon: 'trending-up' },
      { id: 'barloss', text: '损耗柱状图', icon: 'chart' },
      { id: 'current', text: '电流积分', icon: 'zap' },
      { id: 'volume', text: '体积排序 / 匹配', icon: 'filter' },
      { id: 'jplot', text: '电流密度场图', icon: 'grid' },
      { id: 'temp', text: '温度赋值', icon: 'sliders' },
      { id: 'matrix', text: 'Matrix 等效', icon: 'command' },
    ],
  },
]

const ALL_IDS = new Set(NAV.flatMap((g) => g.items.map((i) => i.id)))

export default function App() {
  return (
    <OinkProvider
      defaultTheme="system"
      defaultAccent="blue"
      locale="zh-CN"
      storageKey="maxwell-post"
    >
      <Shell />
      <Toaster />
      <Confirmer />
    </OinkProvider>
  )
}

function Shell() {
  const [page, setPage] = useState(() => {
    try {
      const p = new URLSearchParams(window.location.search).get('page')
      return p && ALL_IDS.has(p) ? p : 'overview'
    } catch {
      return 'overview'
    }
  })
  const [status, setStatus] = useState<StatusResp | null>(null)
  const [appState, setAppState] = useState<AppStateResp | null>(null)
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [showLog, setShowLog] = useState(true)
  const [bar, setBar] = useState({ msg: '就绪', error: false })
  const [sortMode, setSortMode] = useState<'default' | 'asc' | 'desc'>('default')
  const [stacks, setStacks] = useState<Record<StackTargetKey, string[]>>({
    temp: [],
    ohmic: [],
    current: [],
    jplot: [],
    barloss: [],
  })

  const { resolvedTheme, setTheme } = useOink()
  const prevRunning = useRef(false)
  const lastRev = useRef(-1)
  const lastLogId = useRef(0)

  const setStatusMsg = useCallback((msg: string) => setBar({ msg, error: false }), [])
  const setStatusError = useCallback((msg: string) => setBar({ msg, error: true }), [])

  const refreshState = useCallback(async () => {
    try {
      const st = await api.get<AppStateResp>('/api/state')
      setAppState(st)
      lastRev.current = st.revision
    } catch {
      /* ignore */
    }
  }, [])

  // ---------------------------------------------------------- 状态 & 日志轮询
  useEffect(() => {
    let alive = true
    const tick = async () => {
      try {
        const s = await api.get<StatusResp>('/api/status')
        if (!alive) return
        setStatus(s)
        const running = !!s.task?.running
        if (s.revision !== lastRev.current) {
          lastRev.current = s.revision
          const full = await api.get<AppStateResp>('/api/state')
          if (alive) setAppState(full)
        }
        if (prevRunning.current && !running) {
          if (s.task?.error) {
            setBar({ msg: `任务失败：${s.task.error}`, error: true })
            toast.danger(s.task.error)
          } else if (s.task?.finished) {
            setBar({ msg: `${s.task.label || '任务'} 完成`, error: false })
            toast.success(`${s.task.label || '任务'} 完成`)
          }
        }
        prevRunning.current = running

        // 增量拉日志
        const lr = await api.get<{ logs: LogEntry[]; last_id: number }>(
          `/api/logs?since=${lastLogId.current}`,
        )
        if (!alive) return
        if (lr.logs && lr.logs.length > 0) {
          lastLogId.current = lr.last_id
          setLogs((prev) => {
            const next = [...prev, ...lr.logs]
            return next.length > 2000 ? next.slice(-1500) : next
          })
        }
      } catch {
        /* 后端启动中 */
      }
    }
    tick()
    const id = window.setInterval(tick, 1200)
    return () => {
      alive = false
      window.clearInterval(id)
    }
  }, [])

  // ---------------------------------------------------------- 全局体积排序候选池
  const sortedCopper = useMemo(() => {
    const cu = [...(appState?.scan?.copper || [])]
    if (sortMode === 'default') return cu
    const vols = appState?.scan?.volumes || {}
    cu.sort((a, b) => {
      const va = vols[a] ?? 0
      const vb = vols[b] ?? 0
      return sortMode === 'asc' ? va - vb : vb - va
    })
    return cu
  }, [appState?.scan?.copper, appState?.scan?.volumes, sortMode])

  const sortedObjects = useMemo(() => {
    const raw = appState?.scan?.objects || []
    const objs = raw.length > 0 ? [...raw] : [...sortedCopper]
    const seen = new Set(objs)
    for (const c of sortedCopper) {
      if (!seen.has(c)) objs.push(c)
    }
    if (sortMode === 'default') return objs
    const cuSet = new Set(sortedCopper)
    const rest = objs.filter((o) => !cuSet.has(o))
    return [...sortedCopper, ...rest]
  }, [appState?.scan?.objects, sortedCopper, sortMode])

  const setStack = useCallback((key: StackTargetKey, items: string[]) => {
    setStacks((prev) => ({ ...prev, [key]: items }))
  }, [])

  const pushToStack = useCallback((key: StackTargetKey, items: string[]) => {
    setStacks((prev) => {
      const cur = prev[key] || []
      const seen = new Set(cur)
      const add = items.filter((x) => !seen.has(x))
      return { ...prev, [key]: [...cur, ...add] }
    })
  }, [])

  // ---------------------------------------------------------- 顶栏操作
  const onScan = async () => {
    try {
      await api.post('/api/scan')
      setStatusMsg('正在扫描 AEDT 当前激活设计…')
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onStop = async () => {
    try {
      await api.post('/api/task/stop')
      setStatusMsg('已发送中止指令')
    } catch (e) {
      setStatusError(errText(e))
    }
  }

  const onQuit = async () => {
    const ok = await confirm({
      title: '退出 MaxwellPost',
      description: '将停止本地 Web 服务（端口 8771）；AEDT 进程不受影响。',
      confirmText: '退出',
    })
    if (!ok) return
    try {
      await api.post('/api/shutdown')
    } catch {
      /* 服务端已关闭 */
    }
    setBar({ msg: '服务已停止，可直接关闭此窗口', error: false })
  }

  const summary = status?.summary || appState?.summary
  const task = status?.task
  const busy = !!task?.running

  const switchPage = useCallback((next: string) => {
    setPage(next)
    requestAnimationFrame(() => {
      const main = document.querySelector('.ok-shell__main') || document.querySelector('main')
      if (main) main.scrollTo({ top: 0 })
    })
  }, [])

  const shared: SharedPageProps = {
    state: appState,
    busy,
    sortMode,
    setSortMode,
    sortedCopper,
    sortedObjects,
    stacks,
    setStack,
    pushToStack,
    navigate: switchPage,
    setStatus: setStatusMsg,
    setStatusError,
    refreshState,
  }

  return (
    <AppShell collapseBelow="md">
      <AppShell.Header>
        <div className="appbar">
          <AppShell.Trigger target="sidebar" />
          <span className="appbar__title">MaxwellPost</span>
          <span className="appbar__sub">Maxwell / PyAEDT 仿真后处理</span>
          <Badge tone={summary?.scanned ? 'success' : 'neutral'} variant="soft">
            {summary?.scanned ? `${summary.project} / ${summary.design}` : '未扫描设计'}
          </Badge>
          {summary?.soltype && (
            <Badge tone="accent" variant="soft">
              {summary.soltype_label}
            </Badge>
          )}
          <span className="appbar__spacer" />
          <Button
            size="sm"
            variant={showLog ? 'soft' : 'ghost'}
            leading={<Icon name="list" size={14} />}
            onClick={() => setShowLog((v) => !v)}
          >
            日志 ({logs.length})
          </Button>
          <Button
            size="sm"
            variant="ghost"
            leading={<Icon name={resolvedTheme === 'dark' ? 'sun' : 'moon'} />}
            onClick={() => setTheme(resolvedTheme === 'dark' ? 'light' : 'dark')}
          >
            {resolvedTheme === 'dark' ? '浅色' : '深色'}
          </Button>
          <Button size="sm" variant="ghost" onClick={onQuit}>
            退出服务
          </Button>
        </div>
      </AppShell.Header>

      <AppShell.Sidebar width={220} label="主导航">
        <Nav aria-label="主导航">
          {NAV.map((g) => (
            <NavGroup key={g.group} label={g.group}>
              {g.items.map((it) => (
                <NavItem
                  key={it.id}
                  icon={it.icon ? <Icon name={it.icon} /> : undefined}
                  current={page === it.id}
                  onClick={() => switchPage(it.id)}
                >
                  {it.text}
                </NavItem>
              ))}
            </NavGroup>
          ))}
        </Nav>
      </AppShell.Sidebar>

      <AppShell.Main>
        <div className="pg-col">
          {/* 顶部全局控制栏与指标卡片（对齐 Clearance Guard） */}
          <Card>
            <CardBody>
              <div className="toolbar">
                <div className="toolbar__group">
                  <Button
                    size="sm"
                    variant="accent"
                    leading={<Icon name="refresh" size={14} />}
                    loading={busy && task?.tag === 'scan'}
                    disabled={busy}
                    onClick={onScan}
                  >
                    扫描当前设计
                  </Button>
                  {busy && (
                    <Button size="sm" variant="danger" onClick={onStop}>
                      中止任务
                    </Button>
                  )}
                  <span className="toolbar__split" />
                  <span className="toolbar__label">坐标系</span>
                  <span className="mp-mono" style={{ fontSize: 12.5 }}>
                    {summary?.cs || '-'}
                  </span>
                  <span className="toolbar__split" />
                  <span className="toolbar__label">求解点</span>
                  <span className="mp-mono" style={{ fontSize: 12.5, color: 'var(--ok-accent-text)' }}>
                    {summary?.solve_point?.label || '默认'}
                  </span>
                </div>

                <span className="toolbar__grow" />

                <div className="toolbar__group">
                  {summary?.results_dir && (
                    <Button
                      size="sm"
                      variant="ghost"
                      leading={<Icon name="folder" size={14} />}
                      onClick={() =>
                        api.post('/api/reveal', { path: summary.results_dir }).catch((e) => toast.danger(errText(e)))
                      }
                    >
                      打开结果目录
                    </Button>
                  )}
                </div>
              </div>

              <div className="stack-gap" />
              <div className="metrics">
                <div className="metric">
                  <span className="metric__label">物体总数</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.objects : '—'}</span>
                </div>
                <div className="metric" data-tone="accent">
                  <span className="metric__label">Copper 实体</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.copper : '—'}</span>
                </div>
                <div className="metric">
                  <span className="metric__label">剖面 (Sheets)</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.sections : '—'}</span>
                </div>
                <div className="metric">
                  <span className="metric__label">场计算器表达式</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.expressions : '—'}</span>
                </div>
                <div className="metric">
                  <span className="metric__label">Report 报表</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.reports : '—'}</span>
                </div>
                <div className="metric">
                  <span className="metric__label">场图 Overlays</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.fieldplots : '—'}</span>
                </div>
                <div className="metric" data-tone="ok">
                  <span className="metric__label">Winding 激励</span>
                  <span className="metric__value">{summary?.scanned ? summary.counts.windings : '—'}</span>
                </div>
              </div>
            </CardBody>
          </Card>

          {/* 12 个功能页面（保持状态不卸载） */}
          <div style={{ display: page === 'overview' ? 'block' : 'none' }}>
            <OverviewPage {...shared} />
          </div>
          <div style={{ display: page === 'flow1' ? 'block' : 'none' }}>
            <Flow1Page {...shared} />
          </div>
          <div style={{ display: page === 'flow2' ? 'block' : 'none' }}>
            <Flow2Page {...shared} />
          </div>
          <div style={{ display: page === 'flow3' ? 'block' : 'none' }}>
            <Flow3Page {...shared} />
          </div>
          <div style={{ display: page === 'winding' ? 'block' : 'none' }}>
            <WindingPage {...shared} />
          </div>
          <div style={{ display: page === 'ohmic' ? 'block' : 'none' }}>
            <OhmicPage {...shared} />
          </div>
          <div style={{ display: page === 'barloss' ? 'block' : 'none' }}>
            <LossBarPage {...shared} />
          </div>
          <div style={{ display: page === 'current' ? 'block' : 'none' }}>
            <CurrentPage {...shared} />
          </div>
          <div style={{ display: page === 'volume' ? 'block' : 'none' }}>
            <VolumePage {...shared} />
          </div>
          <div style={{ display: page === 'jplot' ? 'block' : 'none' }}>
            <JPlotPage {...shared} />
          </div>
          <div style={{ display: page === 'temp' ? 'block' : 'none' }}>
            <TempPage {...shared} />
          </div>
          <div style={{ display: page === 'matrix' ? 'block' : 'none' }}>
            <MatrixPage {...shared} />
          </div>

          {showLog && (
            <LogPanel
              logs={logs}
              onCleared={() => {
                setLogs([])
                lastLogId.current = 0
              }}
            />
          )}
        </div>
      </AppShell.Main>

      <AppShell.Footer>
        <div
          className={
            bar.error
              ? 'statusbar statusbar--error'
              : busy
                ? 'statusbar statusbar--busy'
                : 'statusbar'
          }
        >
          <span className="statusbar__dot" />
          <span className="statusbar__text">{bar.msg}</span>
          <span className="statusbar__spacer" />
          {busy && task && (
            <span className="statusbar__task">
              {task.label} · {task.elapsed}s
            </span>
          )}
          {!busy && summary?.scanned_at && (
            <span className="statusbar__task">上次扫描 {summary.scanned_at}</span>
          )}
        </div>
      </AppShell.Footer>
    </AppShell>
  )
}
