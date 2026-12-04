import { StatTile } from "../../design";
import type { PipelineLedgerOverview } from "../../bridge/types";

/** The Pipeline ledger's headline scores, repeated on the dashboard. */
export function ScoresRow({ summary, onOpen }: { summary: PipelineLedgerOverview["summary"]; onOpen?: () => void }) {
  return (
    <section aria-labelledby="scores-heading" data-testid="scores-row">
      <div className="mb-2 flex items-center justify-between">
        <h2 id="scores-heading" className="text-sm font-semibold text-text-primary">
          Scores
        </h2>
        {onOpen && (
          <button
            type="button"
            onClick={onOpen}
            className="text-xs font-medium text-accent-primary underline rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
          >
            Open Pipeline ledger
          </button>
        )}
      </div>
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        <StatTile label="Accepted changes (30 days)" value={String(summary.acceptedChanges30d)} />
        <StatTile
          label="Cost per accepted change"
          value={`$${summary.costPerAcceptedUsdEst.toFixed(2)}${summary.isEstimate ? " est." : ""}`}
        />
        <StatTile label="Regression rate" value={`${summary.regressionRatePct.toFixed(1)}%`} />
        <StatTile label="Gold saved" value={`${summary.goldSavedTasks} tasks`} />
      </div>
    </section>
  );
}
