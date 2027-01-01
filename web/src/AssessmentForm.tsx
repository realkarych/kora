import { useLayoutEffect, useRef, useState } from 'react'
import { readAuthMode } from './api/currentSession'
import { judgeCommand, validQuestion, type JudgeSettings } from './api/judgeSettings'
import type { Review } from './api/runReview'
import { restoreFocus } from './runNavigation'

type Props = {
  view: Review
  submit: (operation: object) => void
  saved: boolean
  busy: boolean
  assessCompleted: number
}

export default function AssessmentForm({ view, submit, saved, busy, assessCompleted }: Props) {
  const { settings } = view
  const [authMode] = useState(readAuthMode)
  const settingsKey = JSON.stringify(settings)
  const [edit, setEdit] = useState<{ base: string; value: JudgeSettings } | null>(null)
  const [task, setTask] = useState('')
  const [expected, setExpected] = useState(() => view.choices[0]?.value ?? '')
  const [judgeConsent, setJudgeConsent] = useState({ token: assessCompleted, checked: false })
  const toggle = useRef<HTMLInputElement>(null)
  useLayoutEffect(() => {
    if (saved && !busy && document.activeElement === document.body) restoreFocus(toggle.current)
  }, [saved, busy])

  const useJudge = judgeConsent.token === assessCompleted && judgeConsent.checked

  const activeEdit = edit?.base === settingsKey ? edit.value : null
  const current = activeEdit ?? settings
  const dirty = settings && current && (settings.enabled !== current.enabled || current.enabled && (
    settings.include_output !== current.include_output || settings.include_input !== current.include_input
    || settings.criterion !== current.criterion))
  const missingSource = current?.enabled && !current.include_input && !current.include_output
  const missingQuestion = current?.enabled && !validQuestion(current.criterion)
  const taskValue = view.recordedTask ?? task
  const expectedValue = view.choices.some(choice => choice.value === expected) ? expected : view.choices[0]?.value ?? ''

  return <>
    {current && <form className="judge-settings" autoComplete="off" onSubmit={event => {
      event.preventDefault()
      if (!busy && dirty && !missingSource && !missingQuestion) submit(judgeCommand(current))
    }}>
      <div className="judge-line">
        <label><input type="checkbox" role="switch" checked={current.enabled} ref={toggle}
          disabled={busy || current.destination === null}
          onChange={event => {
            const defaults = !activeEdit && !current.enabled ? { include_output: current.allow_output, include_input: false } : {}
            setEdit({ base: settingsKey, value: { ...current, ...defaults, enabled: event.target.checked } })
          }} />AI judge</label>
        <code><bdi>{current.step}</bdi></code>
      </div>
      {current.destination === null && (authMode === 'local'
        ? <p>To enable the Personal judge, run <code>kora down</code>, then <code>KORA_PERSONAL_JUDGE=1 kora setup</code> and refresh this review.</p>
        : <p>Ask an administrator to configure a judge and allow step data for this namespace.</p>)}
      {current.criterion_from_graph && <p>Question from graph · <bdi>{current.criterion}</bdi></p>}
      {current.enabled && <>
        <div className="judge-line">
          <label><input type="checkbox" checked={current.include_output} disabled={busy || !current.allow_output}
            onChange={event => { setEdit({ base: settingsKey, value: { ...current, include_output: event.target.checked } }) }} />Step output</label>
          <label><input type="checkbox" checked={current.include_input} disabled={busy || !current.allow_input}
            onChange={event => { setEdit({ base: settingsKey, value: { ...current, include_input: event.target.checked } }) }} />Step inputs</label>
        </div>
        {missingSource && <p role="status">Select at least one available source.</p>}
        {!current.criterion_from_graph && <label>Judge question<input required value={current.criterion ?? ''} aria-invalid={missingQuestion}
            disabled={busy}
            onChange={event => { setEdit({ base: settingsKey, value: { ...current, criterion: event.target.value } }) }} />
            {missingQuestion && <span>Enter 1 to 512 printable characters on one line.</span>}</label>}
        <p>Step inputs and output may be confidential. Each time you choose Assess on this version and the required check passes,
          Kora may send the selected data to <bdi>{current.destination ?? 'the configured judge'}</bdi> and incur a charge.</p>
      </>}
      {dirty && <div className="judge-line">
        <button type="submit" disabled={busy || missingSource || missingQuestion}>Save AI judge</button>
        <button type="button" disabled={busy} onClick={() => { setEdit(null); restoreFocus(toggle.current) }}>Discard changes</button>
        <span role="status">Save or discard changes before assessing.</span>
      </div>}
    </form>}
    <form onSubmit={event => {
      event.preventDefault()
      if (busy || dirty) return
      const judge = settings ? { judge_revision: settings.revision } : { judge: view.judge && useJudge }
      submit({ action: 'assess', expected: expectedValue, task_id: taskValue, ...judge })
    }}>
      <label>Task reference<input name="task" required maxLength={64} value={taskValue}
        readOnly={view.recordedTask !== null} disabled={busy}
        onChange={event => { setTask(event.target.value) }} /></label>
      <p className="workflow-context">{view.recordedTask !== null
        ? 'Using the task reference already recorded on this run. Repeat assessments on this run must use the same task reference.'
        : 'Enter a task reference for this run. Later assessments on this run will reuse it.'}</p>
      <label>{view.outcomes ? 'Expected outcome' : 'Expected action'}<select name="expected" required value={expectedValue}
        disabled={busy} onChange={event => { setExpected(event.target.value) }}>
        {view.choices.map(choice => <option key={choice.value} value={choice.value}>{choice.label}</option>)}
      </select></label>
      {view.judge && <label><input type="checkbox" name="judge" checked={useJudge} disabled={busy}
        onChange={event => { setJudgeConsent({ token: assessCompleted, checked: event.target.checked }) }} /> Send sanitized evidence to the configured judge</label>}
      <button disabled={busy || !!dirty}>{settings ? 'Assess' : 'Evaluate'}</button>
    </form>
  </>
}
