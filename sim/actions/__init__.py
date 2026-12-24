"""Control actions from rApps (rapp.action.v1): energy-saving sleep and wake of cells.

state.py    the sleep spans of every cell
handler.py  decisions (applied / rejected with a reason) and control_result records
sources.py  live requests (Kafka), a replayed action log, scripted requests (tests)
"""
