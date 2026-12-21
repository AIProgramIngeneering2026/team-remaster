"""Atomic first-writer-wins operations shared by both SQL adapters."""

from remaster.advisor import Advice
from remaster.proposal import Decision, Proposal


_SELECT = """SELECT p.*, d.decision FROM proposals p
             LEFT JOIN proposal_decisions d ON d.proposal_id = p.id"""


def _read(row) -> Proposal | None:
    if row is None:
        return None
    return Proposal(
        id=row["id"], job_id=row["job_id"], advice=Advice.model_validate_json(row["advice"]),
        decision=Decision.model_validate_json(row["decision"]) if row["decision"] else None,
    )


class SQLProposals:
    def _proposal_connection(self, *, write: bool):
        raise NotImplementedError

    _param = "?"

    def proposal_for(self, job_id: str) -> Proposal | None:
        with self._proposal_connection(write=False) as db:
            return _read(db.execute(
                f"{_SELECT} WHERE job_id = {self._param}", (job_id,)
            ).fetchone())

    def publish(self, proposal: Proposal) -> Proposal:
        # A concurrent insert may win. Read its result in the next statement.
        p = self._param
        with self._proposal_connection(write=True) as db:
            db.execute(
                f"INSERT INTO proposals (id, job_id, advice) VALUES ({p}, {p}, {p}) "
                "ON CONFLICT (job_id) DO NOTHING",
                (proposal.id, proposal.job_id, proposal.advice.model_dump_json()),
            )
            saved = _read(db.execute(
                f"{_SELECT} WHERE job_id = {p}", (proposal.job_id,)
            ).fetchone())
            assert saved is not None
            return saved

    def decide(self, proposal_id: str, decision: Decision) -> Proposal | None:
        p = self._param
        with self._proposal_connection(write=True) as db:
            db.execute(
                f"INSERT INTO proposal_decisions (decision, proposal_id) "
                f"SELECT {p}, id FROM proposals WHERE id = {p} "
                "ON CONFLICT (proposal_id) DO NOTHING",
                (decision.model_dump_json(), proposal_id),
            )
            return _read(db.execute(
                f"{_SELECT} WHERE id = {p}", (proposal_id,)
            ).fetchone())
