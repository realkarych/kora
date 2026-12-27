import type { ReactNode } from 'react'
import { commit, localRepair, type BoundItem, type Review, type Status, type Target } from './api/boundInbox'
import { JsonEvidence } from './Inbox'
import { visible } from './traceEvidence'

const labels = {
  pending: ['○', 'Pending'], approved: ['✓', 'Approved'], rejected: ['×', 'Rejected'],
  expired: ['–', 'Expired'], invalidated: ['×', 'Invalidated'],
}

export function BoundStatus({ status }: { status: Status }) {
  return <strong className="bound-state" data-status={status}>
    <span aria-hidden="true">{labels[status][0]}</span>{labels[status][1]}
  </strong>
}

function observationNote(item: BoundItem) {
  if (item.error?.reason === 'candidate_moved') return { text: 'Candidate moved', caution: true }
  if (item.error?.reason === 'vcs_ref_missing') return { text: 'Candidate reference missing', caution: true }
  if (!item.observed_head_sha) return { text: 'No head observation recorded', caution: false }
  if (item.observed_head_sha !== item.bound_commit_sha) return { text: 'Last observed head differs', caution: true }
  return { text: 'Last observed head matched', caution: false }
}

export function CommitTarget({ item }: { item: BoundItem }) {
  const ref = item.target_ref
  const note = observationNote(item)
  return <span className="bound-target">
    {!ref ? <span>Repository and branch unavailable</span>
      : ref.repo.length + ref.branch.length > 512 ? <span>Open review for the full repository and branch</span>
        : <span><bdi className="bound-repo">{visible(ref.repo)}</bdi> on <bdi>{visible(ref.branch)}</bdi></span>}
    <span className="bound-note" data-caution={note.caution}>{note.text}</span>
    <span>Bound commit <code>{item.bound_commit_sha}</code></span>
  </span>
}

function Producer({ who }: { who: Target['pushed_by'] }) {
  return <><bdi>{visible(who.display_name)}</bdi> ({who.kind})
    <code>{visible(who.provider_instance)} / {visible(who.stable_id)}</code></>
}

function Publication({ destination }: {
  destination: NonNullable<NonNullable<ReturnType<typeof localRepair>>['destination']>
}) {
  const live = destination.mode === 'github'
  return <section className="bound-warning" aria-label="Publication destination">
    <h3>{live ? 'Draft pull request on GitHub' : 'GitHub simulation'}</h3>
    <p>{live
      ? 'Approval lets Kora push this exact commit to a new branch and open one draft pull request. Kora will not merge it.'
      : 'Approval runs the draft exercise locally. No code goes to GitHub.'}</p>
    <dl className="bound-facts">
      <dt>Repository</dt><dd><code>{destination.owner}/{destination.repository}</code></dd>
      <dt>Base branch</dt><dd><code>{visible(destination.base_branch)}</code></dd>
      <dt>Repository ID</dt><dd>{destination.repository_id}</dd>
      <dt>App ID</dt><dd>{destination.app_id}</dd>
      <dt>Installation ID</dt><dd>{destination.installation_id}</dd>
      <dt>Bot ID</dt><dd>{destination.bot_account_id}</dd>
    </dl>
  </section>
}

function RepairEvidence({ repair, revision }: { repair: NonNullable<ReturnType<typeof localRepair>>; revision: string }) {
  const lines = visible(repair.diff).split(/(?<=\n)/u)
  const hunk = lines.findIndex(line => line.startsWith('@@ '))
  return <details className="bound-repair" data-disclosure={'repair-' + revision}>
    <summary data-focus="repair">Local repair diff and reports (untrusted)</summary>
    <p>These excerpts come from the request. Compare them with the bound commit and saved artifacts before deciding.</p>
    <h4>Review question</h4>
    <pre role="region" tabIndex={0} aria-label="Review question">{visible(repair.question)}</pre>
    <h4>Proposed diff</h4>
    <pre className="bound-patch" role="region" tabIndex={0} aria-label="Proposed diff">{lines.map((line, index) => {
      if (hunk < 0 || index <= hunk || (line[0] !== '+' && line[0] !== '-')) return line
      return <span key={index} data-change={line[0] === '+' ? 'Added' : 'Removed'}>{line}</span>
    })}</pre>
    <h4>Baseline report</h4>
    <pre role="region" tabIndex={0} aria-label="Baseline report">{visible(repair.baseline)}</pre>
    <h4>Verification report</h4>
    <pre role="region" tabIndex={0} aria-label="Verification report">{visible(repair.verification)}</pre>
  </details>
}

function Diff({ target, disclosures }: { target: Target; disclosures?: ReadonlyMap<string, boolean> }) {
  const { repo, branch, commit: head, base_commit: base, changed_paths: paths, diff_stat: stat } = target
  const local = target.pushed_by.kind === 'local_service'
  const github = /^[\w-]+\/[\w.-]+$/u.test(repo) && !/\/\.{1,2}$/u.test(repo)
  const root = 'https://github.com/' + repo
  const compare = github && commit(base) && target.compare_url === root + '/compare/' + base + '...' + head
  const single = github && target.commit_url === root + '/commit/' + head
  return <>
    <h3>Proposed changes</h3>
    <dl className="bound-facts">
      <dt>Repository</dt><dd><code>{visible(repo)}</code></dd>
      <dt>Branch</dt><dd><code>{visible(branch)}</code></dd>
      <dt>Base commit</dt><dd><code>{visible(base)}</code></dd>
      <dt>{local ? 'Prepared by' : 'Pushed by'}</dt><dd><Producer who={target.pushed_by} /></dd>
      {target.opened_by && <><dt>Opened by</dt><dd><Producer who={target.opened_by} /></dd></>}
    </dl>
    {!local && <p className="bound-links">{compare ? <a data-focus="compare" rel="noreferrer noopener" target="_blank" href={target.compare_url}>Compare these commits on GitHub</a>
      : 'No verified comparison link available.'}
      {single && <a data-focus="commit" rel="noreferrer noopener" target="_blank" href={target.commit_url}>Open commit on GitHub</a>}</p>}
    {stat ? <JsonEvidence title="Diff stat" json={stat} disclosures={disclosures} /> : <p>No diff statistics supplied.</p>}
    {paths.length ? <details data-disclosure="paths" open={paths.length <= 8}><summary data-focus="paths">Changed paths ({paths.length})</summary>
      <JsonEvidence title="Changed paths" json={paths.join('\n')} disclosures={disclosures} />
    </details> : <p>No changed paths supplied.</p>}
  </>
}

export default function BoundEvidence({ namespace, review, children, disclosures }: {
  namespace: string; review: Review; children: ReactNode; disclosures?: ReadonlyMap<string, boolean>
}) {
  const { item, cost, revision, raw } = review
  const repair = localRepair(item)
  const title = raw ? 'Original review JSON' : 'Request form'
  const json = <JsonEvidence title={title} json={raw ?? JSON.stringify(item.form, null, 2)} disclosures={disclosures} />
  const digests = Object.entries(item.bound_digests)
  const moved = item.error?.reason === 'candidate_moved'
  return <article>
    <div className="bound-title">
      <h2 tabIndex={-1}>Review commit · <code>{item.step}</code></h2>
      <BoundStatus status={item.status} />
    </div>
    {item.error && <div className="bound-warning">
      {moved && <p>The candidate head moved. This request no longer applies.</p>}
      {item.error.reason === 'vcs_ref_missing' && <p>The candidate reference is missing.</p>}
      <code>{item.error.error_class} / {item.error.reason}</code>
    </div>}
    <div className="bound-columns">
      <div>
        <dl className="bound-hashes">
          <dt>{moved ? 'Original bound commit' : 'Bound commit'}</dt><dd><code>{item.bound_commit_sha}</code></dd>
          <dt>Last observed head</dt><dd>{item.observed_head_sha ? <code>{item.observed_head_sha}</code> : 'No observation recorded.'}</dd>
        </dl>
        {item.target_ref ? <Diff target={item.target_ref} disclosures={disclosures} /> : <p>No target reference or diff available for this request.</p>}
        {repair && <RepairEvidence repair={repair} revision={revision} />}
        <h3>Bound evidence</h3>
        <p>{digests.length ? 'SHA-256 digests identify evidence. They do not show whether checks passed.' : 'No evidence digests supplied.'}</p>
        <p><a data-focus="history" rel="noreferrer noopener" target="_blank" href={`/console/runs/${namespace}/${item.run_id}`}>
          Open run history (new tab)</a> to inspect saved artifacts and external action status when available.</p>
        {digests.length > 0 && <dl className="bound-hashes">{digests.map(([name, digest]) => <div key={name}>
          <dt>{name}</dt><dd><code>{digest}</code></dd>
        </div>)}</dl>}
        {item.context_artifact_version_id
          ? <p>Context artifact <code>art_{item.context_artifact_version_id}</code></p>
          : <p>No context artifact supplied.</p>}
      </div>
      <div>
        <h3>Request details</h3>
        <dl className="bound-facts">
          {repair?.request && <>
            <dt>GitHub issue</dt><dd>#{repair.request.issue_number} · kora-fix</dd>
            <dt>Requested by</dt><dd>GitHub user ID {repair.request.sender_id}</dd>
            <dt>CI failure</dt><dd>Run {repair.request.run_id} · attempt {repair.request.attempt}</dd>
            <dt>Repository ID</dt><dd>{repair.request.repository_id}</dd>
          </>}
          <dt>Run</dt><dd><code>{item.run_id}</code></dd>
          <dt>Graph version</dt><dd><code>{item.graph_version_id}</code></dd>
          <dt>Request</dt><dd><code>{item.id}</code></dd>
          <dt>Channel</dt><dd><code>{item.channel}</code></dd>
          <dt>Deadline</dt><dd>{item.deadline ? <time dateTime={item.deadline}>{item.deadline}</time> : 'None'}</dd>
        </dl>
        {cost ? <p>Estimated cost {cost.usd_estimate === null ? cost.pricing_status.replaceAll('_', ' ') : '$' + cost.usd_estimate}
          {' · '}{cost.completeness} coverage</p> : <p>No cost snapshot supplied.</p>}
        <details data-disclosure="revision"><summary data-focus="revision">Revision and cost evidence</summary>
          <dl className="bound-hashes">
            <dt>Revision</dt><dd><code>{revision}</code></dd>
            {item.cost_digest && <><dt>Cost SHA-256</dt><dd><code>{item.cost_digest}</code></dd></>}
          </dl>
          {cost && <JsonEvidence title="Cost snapshot" json={JSON.stringify(cost, null, 2)} disclosures={disclosures} />}
        </details>
        {repair ? <details data-disclosure={'repair-json-' + revision}>
          <summary data-focus="repair-json">{title} (untrusted JSON)</summary>
          {json}
        </details> : <><h3>{title}</h3>{json}</>}
        {repair?.destination && <Publication destination={repair.destination} />}
        {children}
      </div>
    </div>
  </article>
}
