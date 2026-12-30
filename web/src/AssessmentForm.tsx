import { useLayoutEffect, useRef, useState } from 'react'
import { readAuthMode } from './api/currentSession'
import { judgeCommand, validQuestion, type JudgeSettings } from './api/judgeSettings'
import type { Review } from './api/runReview'
import { restoreFocus } from './runNavigation'

type Props = {
  view: Review
  submit: (operation: object) => void
  saved: boolean
}

export default function AssessmentForm({ view, submit, saved }: Props) {
  const { settings } = view
  const [authMode] = useState(readAuthMode)
  const [edit, setEdit] = useState<JudgeSettings | null>(null)
  const toggle = useRef<HTMLInputElement>(null)
  useLayoutEffect(() => {
    if (saved && document.activeElement === document.body) restoreFocus(toggle.current)
  }, [saved])

  const current = edit ?? settings
  const dirty = settings && current && (settings.enabled !== current.enabled || current.enabled && (
    settings.include_output !== current.include_output || settings.include_input !== current.include_input
    || settings.criterion !== current.criterion))
  const missingSource = current?.enabled && !current.include_input && !current.include_output
  const missingQuestion = current?.enabled && !validQuestion(current.criterion)

  return <>
    {current && <form className="judge-settings" autoComplete="off" onSubmit={event => {
      event.preventDefault()
      if (dirty && !missingSource && !missingQuestion) submit(judgeCommand(current))
    }}>
      <div className="judge-line">
        <label><input type="checkbox" role="switch" checked={current.enabled} ref={toggle}
          disabled={current.destination === null}
          onChange={event => {
            const defaults = !edit && !current.enabled ? { include_output: current.allow_output, include_input: false } : {}
            setEdit({ ...current, ...defaults, enabled: event.target.checked })
          }} />AI judge</label>
        <code><bdi>{current.step}</bdi></code>
      </div>
      {current.destination === null && (authMode === 'local'
        ? <p>To enable the Personal judge, run <code>kora down</code>, then <code>KORA_PERSONAL_JUDGE=1 kora setup</code> and refresh this review.</p>
        : <p>Ask an administrator to configure a judge and allow step data for this namespace.</p>)}
      {current.criterion_from_graph && <p>Question from graph · <bdi>{current.criterion}</bdi></p>}
      {current.enabled && <>
        <div className="judge-line">
          <label><input type="checkbox" checked={current.include_output} disabled={!current.allow_output}
            onChange={event => { setEdit({ ...current, include_output: event.target.checked }) }} />Step output</label>
          <label><input type="checkbox" checked={current.include_input} disabled={!current.allow_input}
            onChange={event => { setEdit({ ...current, include_input: event.target.checked }) }} />Step inputs</label>
        </div>
        {missingSource && <p role="status">Select at least one available source.</p>}
        {!current.criterion_from_graph && <label>Judge question<input required value={current.criterion ?? ''} aria-invalid={missingQuestion}
            onChange={event => { setEdit({ ...current, criterion: event.target.value }) }} />
            {missingQuestion && <span>Enter 1 to 512 printable characters on one line.</span>}</label>}
        <p>Step inputs and output may be confidential. Each time you choose Assess on this version and the required check passes,
          Kora may send the selected data to <bdi>{current.destination ?? 'the configured judge'}</bdi> and incur a charge.</p>
      </>}
      {dirty && <div className="judge-line">
        <button type="submit" disabled={missingSource || missingQuestion}>Save AI judge</button>
        <button type="button" onClick={() => { setEdit(null); restoreFocus(toggle.current) }}>Discard changes</button>
        <span role="status">Save or discard changes before assessing.</span>
      </div>}
    </form>}
    <form onSubmit={event => {
      event.preventDefault()
      if (dirty) return
      const form = new FormData(event.currentTarget)
      const judge = settings ? { judge_revision: settings.revision } : { judge: view.judge && form.has('judge') }
      submit({ action: 'assess', expected: form.get('expected'), task_id: form.get('task'), ...judge })
    }}>
      <label>Task reference<input name="task" required maxLength={64} /></label>
      <label>{view.outcomes ? 'Expected outcome' : 'Expected action'}<select name="expected" required>
        {view.choices.map(choice => <option key={choice.value} value={choice.value}>{choice.label}</option>)}
      </select></label>
      {view.judge && <label><input type="checkbox" name="judge" /> Send sanitized evidence to the configured judge</label>}
      <button disabled={!!dirty}>{settings ? 'Assess' : 'Evaluate'}</button>
    </form>
  </>
}
