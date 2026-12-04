"""What the assistant may return: a closed schema, used as the structured-output format.

Open-ended data (parameter values, IR changes) travels as JSON strings because structured
outputs need every object closed. The app parses and validates those strings itself; the
schema only guarantees the shape of the envelope.
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class _Closed(BaseModel):
  model_config = ConfigDict(extra="forbid")


class ValueSpec(_Closed):
  name: str = Field(description="Protocol parameter name, exactly as listed for the template")
  value_json: str = Field(description='The value as JSON: a number like 24, true/false, or a list like [0, 20, 40]')
  quote: Optional[str] = Field(
    description="The exact words from the user's latest message that state this value (copied "
                "verbatim). null when you are recommending or assuming the value.")


class NewExperiment(_Closed):
  template: str = Field(description="Protocol template id")
  name: str = Field(description="Short experiment name")
  lab_id: Optional[str] = Field(description="Lab id to run it in, or null")
  values: List[ValueSpec] = Field(description="Parameters that differ from the template defaults")


class NewLab(_Closed):
  name: str = Field(description="Short lab name, e.g. 'ELISA workcell'")
  instruments: List[str] = Field(
    description="Instrument library definition ids, one entry per instrument (repeat an id for two of them). "
                "Benches are added automatically.")


class DesignedExperiment(_Closed):
  name: str = Field(description="Short experiment name")
  lab_id: Optional[str] = Field(description="Id of an existing lab to run it in; null when new_lab is given")
  experiment_json: str = Field(
    description="The experiment as one JSON object, following the design reference: description, objective, "
                "protocol (name, procedure, assumptions, parameters), instruments (roles), resources, operations")


class ProposedChange(_Closed):
  summary: str = Field(description="One line for the user describing this change")
  change_json: str = Field(description="One change object as JSON, following the change reference")


class ProposedScenario(_Closed):
  name: str = Field(description="Short scenario name, e.g. 'Second heater-shaker'")
  rationale: str = Field(description="Why this scenario is worth comparing, in one or two sentences")
  variation_json: str = Field(description="The variation as one JSON object, following the scenario reference")


class AssistantOutput(_Closed):
  intent: Literal["create_experiment", "design_experiment", "modify_experiment", "propose_scenario", "answer", "clarify"]
  reply: str = Field(description="Your answer to the user: short, plain text, no tables")
  new_experiment: Optional[NewExperiment] = Field(description="Only for create_experiment (a protocol template fits)")
  design: Optional[DesignedExperiment] = Field(
    description="Only for design_experiment: a protocol written step by step when no template fits")
  new_lab: Optional[NewLab] = Field(
    description="With create_experiment or design_experiment, when no existing lab has the instruments the "
                "user wants: the lab to build. Otherwise null")
  parameter_updates: List[ValueSpec] = Field(description="Protocol parameter changes (modify_experiment)")
  other_changes: List[ProposedChange] = Field(description="Any other IR changes (modify_experiment)")
  missing_information: List[str] = Field(
    description="Questions for the user: the values you had to choose that matter most for the outcome, "
                "or what you need to know before you can propose anything")
  assumptions: List[str] = Field(description="Values or facts you assumed, so the user can check them")
  suggested_objective: Optional[Literal["makespan", "fifo", "waiting", "balance"]] = Field(
    description="A scheduling objective to try, if the user asked about time or throughput; else null")
  scenario: Optional[ProposedScenario] = Field(
    description="Only for propose_scenario: a what-if scenario over the current experiment; else null")
