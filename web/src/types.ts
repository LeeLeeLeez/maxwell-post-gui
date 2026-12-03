export interface SolvePoint {
  setup: string
  freq: string
  pins: [string, string][]
  label: string
}

export interface Summary {
  scanned: boolean
  scanned_at: string
  project: string
  design: string
  cs: string
  soltype: string
  soltype_label: string
  results_dir: string
  results_size?: number
  results_files?: number
  counts: {
    objects: number
    copper: number
    sections: number
    expressions: number
    reports: number
    fieldplots: number
    windings: number
  }
  solve_point: SolvePoint | null
  python: string
  python_exists: boolean
}

export interface TaskState {
  running: boolean
  tag: string
  label: string
  started_at: number
  elapsed: number
  exit_code: number | null
  error: string
  finished: boolean
}

export interface StatusResp {
  ok: boolean
  revision: number
  summary: Summary
  task: TaskState
  matrix_available: boolean
}

export interface ScanData {
  project?: string
  design?: string
  cs?: string
  soltype?: string
  objects?: string[]
  copper?: string[]
  sheets?: string[]
  sections?: string[]
  expressions?: string[]
  reports?: string[]
  fplots?: string[]
  fieldplots?: string[]
  windings?: string[]
  volumes?: Record<string, number>
  centers?: Record<string, [number, number, number]>
  setups?: string[]
  varcols?: Record<string, string[]>
  varsolved?: Record<string, string[]>
  varunsolved?: string[]
  varinfo?: Record<string, string[]>
  results?: { dir?: string; size?: number; files?: number }
}

export interface BarCache {
  ready: boolean
  report: string
  project: string
  design: string
  sweep: string
  freq: number | null
  points: string[]
  series: Record<string, (number | null)[]>
  pool: Record<string, number>
  selected_point: number | null
}

export interface CurBarData {
  ready: boolean
  labels: string[]
  rms: number[]
  peak: number[]
  project: string
  design: string
  setup: string
  warnings: string[]
}

export interface FlowProject {
  project: string
  name?: string
  designs: { name: string; soltype?: string; designtype?: string; active?: boolean }[]
}

export interface FlowStepState {
  ok: boolean
  msg: string
  data?: any
}

export interface FlowState {
  projects: FlowProject[]
  src_project: string
  src_design: string
  tgt_project: string
  tgt_design: string
  keep_via: string
  steps: Record<string, FlowStepState>
}

export interface AppStateResp {
  ok: boolean
  revision: number
  summary: Summary
  scan: ScanData
  solve_point: SolvePoint | null
  bar_cache: BarCache
  cur_bar: CurBarData
  temps: Record<string, any>
  flow: FlowState
}

export interface LogEntry {
  id: number
  ts: string
  text: string
  level: '' | 'info' | 'ok' | 'err'
}

export type StackTargetKey = 'temp' | 'ohmic' | 'current' | 'jplot' | 'barloss'

export interface SharedPageProps {
  state: AppStateResp | null
  busy: boolean
  sortMode: 'default' | 'asc' | 'desc'
  setSortMode: (m: 'default' | 'asc' | 'desc') => void
  sortedCopper: string[]
  sortedObjects: string[]
  stacks: Record<StackTargetKey, string[]>
  setStack: (key: StackTargetKey, items: string[]) => void
  pushToStack: (key: StackTargetKey, items: string[]) => void
  navigate: (page: string) => void
  setStatus: (msg: string) => void
  setStatusError: (msg: string) => void
  refreshState: () => Promise<void>
}

export interface MatrixPort {
  name: string
  chain_mode: 'series' | 'parallel'
  segments: { branches: [string, number][][] }[]
}

export interface MatrixComputeResp {
  ok: boolean
  names: string[]
  pnames: string[]
  M: number
  K: number
  unused_layers: string[]
  l_unit_out: string
  r_unit_out: string
  Lp: number[][]
  Rp: number[][] | null
  t_equiv: {
    prim: string
    sec: string
    unit: string
    rows: { param: string; value: string; note: string }[]
  } | null
}
