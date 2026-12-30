import { hash } from './candidates'
import { exactMatch, hasExactKeys, isRecord } from './runEvents'

export type JudgeSettings = {
  enabled: boolean
  include_output: boolean
  include_input: boolean
  criterion: string | null
  criterion_from_graph: boolean
  allow_output: boolean
  allow_input: boolean
  revision: string
  step: string
  destination: string | null
}

export function validQuestion(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && exactMatch(/^[\p{L}\p{M}\p{N}\p{P}\p{S} ]{1,512}$/u, value)
}

export function judgeSettings(value: unknown): JudgeSettings {
  if (!isRecord(value) || !hasExactKeys(value, ['enabled', 'include_output', 'include_input', 'criterion',
    'criterion_from_graph', 'allow_output', 'allow_input', 'revision', 'step', 'destination'])) throw new Error()
  const { enabled, include_output, include_input, criterion, criterion_from_graph, allow_output, allow_input,
    revision, step, destination } = value
  if (typeof enabled !== 'boolean' || typeof include_output !== 'boolean' || typeof include_input !== 'boolean'
    || typeof criterion_from_graph !== 'boolean' || typeof allow_output !== 'boolean' || typeof allow_input !== 'boolean'
    || !hash(revision) || typeof step !== 'string' || !step || step.length > 64
    || (destination !== null && !validQuestion(destination))
    || (criterion !== null && !validQuestion(criterion)) || ((enabled || criterion_from_graph) && !criterion)
    || (enabled && (destination === null || !include_output && !include_input || include_output && !allow_output || include_input && !allow_input))) throw new Error()
  return { enabled, include_output, include_input, criterion, criterion_from_graph, allow_output, allow_input,
    revision, step, destination }
}

export function judgeCommand(settings: JudgeSettings) {
  const { revision, enabled, include_output, include_input, criterion, criterion_from_graph } = settings
  return { action: 'judge_settings', revision, enabled, include_output: enabled && include_output,
    include_input: enabled && include_input, criterion: enabled && !criterion_from_graph ? criterion : null }
}
