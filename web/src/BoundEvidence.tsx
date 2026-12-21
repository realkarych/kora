import type { ReactNode } from 'react'
import { commit, type BoundItem, type Review, type Status, type Target } from './api/boundInbox'
import { JsonEvidence } from './Inbox'

const labels = {
  pending: ['○', 'Pending'], approved: ['✓', 'Approved'], rejected: ['×', 'Rejected'],
  expired: ['–', 'Expired'], invalidated: ['×', 'Invalidated'],
}

export function BoundStatus({ status }: { status: Status }) {
  return <strong className="bound-state" data-status={status}>
    <span aria-hidden="true">{labels[status][0]}</span>{labels[status][1]}
  </strong>
}

function printable(value: string) {
  return value.replace(/[\p{Bidi_Control}\p{Zl}\p{Zp}]/gu, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'))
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
        : <span><bdi className="bound-repo">{printable(ref.repo)}</bdi> on <bdi>{printable(ref.branch)}</bdi></span>}
    <span className="bound-note" data-caution={note.caution}>{note.text}</span>
    <span>Bound commit <code>{item.bound_commit_sha}</code></span>
  </span>
}

function Producer({ who }: { who: Target['pushed_by'] }) {
  return <><bdi>{printable(who.display_name)}</bdi> ({who.kind})
    <code>{printable(who.provider_instance)} / {printable(who.stable_id)}</code></>
}

function Diff({ target, disclosures }: { target: Target; disclosures?: ReadonlyMap<string, boolean> }) {
  const { repo, branch, commit: head, base_commit: base, changed_paths: paths, diff_stat: stat } = target
  const github = /^[\w-]+\/[\w.-]+$/u.test(repo) && !/\/\.{1,2}$/u.test(repo)
  const root = 'https://github.com/' + repo
  const compare = github && commit(base) && target.compare_url === root + '/compare/' + base + '...' + head
  const single = github && target.commit_url === root + '/commit/' + head
  return <>
    <h3>Proposed changes</h3>
    <dl className="bound-facts">
      <dt>Repository</dt><dd><code>{printable(repo)}</code></dd>
      <dt>Branch</dt><dd><code>{printable(branch)}</code></dd>
      <dt>Base commit</dt><dd><code>{printable(base)}</code></dd>
      <dt>Pushed by</dt><dd><Producer who={target.pushed_by} /></dd>
      {target.opened_by && <><dt>Opened by</dt><dd><Producer who={target.opened_by} /></dd></>}
    </dl>
    <p className="bound-links">{compare ? <a data-focus="compare" rel="noreferrer noopener" target="_blank" href={target.compare_url}>Compare these commits on GitHub</a>
      : 'No verified comparison link available.'}
      {single && <a data-focus="commit" rel="noreferrer noopener" target="_blank" href={target.commit_url}>Open commit on GitHub</a>}</p>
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
        <h3>{raw ? 'Original review JSON' : 'Request form'}</h3>
        <JsonEvidence title={raw ? 'Original review JSON' : 'Request form'} json={raw ?? JSON.stringify(item.form, null, 2)}
          disclosures={disclosures} />
        {children}
      </div>
    </div>
  </article>
}
