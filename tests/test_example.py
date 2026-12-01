import dataclasses
import importlib.util
import json
import pathlib
import tempfile
import unittest

EXAMPLES = pathlib.Path(__file__).parent.parent / "examples"


def load_example(name: str):
  spec = importlib.util.spec_from_file_location(name, EXAMPLES / f"{name}.py")
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


class TestSimpleExperiment(unittest.IsolatedAsyncioTestCase):
  async def test_labsim_absorbance_rises_with_dye_on_every_plate(self):
    example = load_example("simple_experiment")
    config = example.ExperimentConfig(plates=3)
    results = await example.main(config, verbose=False, save=False)
    self.assertEqual(sorted(results), ["assay1", "assay2", "assay3"])
    for by_dye in results.values():
      means = [sum(v) / len(v) for v in by_dye.values()]
      self.assertEqual(means, sorted(means))
      self.assertGreater(means[-1] - means[0], 0.2)

  async def test_runs_on_pylabrobot_builtin_simulators(self):
    example = load_example("simple_experiment")
    config = example.ExperimentConfig(backends="plr")
    results = await example.main(config, verbose=False, save=False)
    self.assertEqual(len(results), 2)

  async def test_parameters_change_the_experiment(self):
    example = load_example("simple_experiment")
    config = example.ExperimentConfig(
      plates=1, dye_volumes_ul=[0, 10, 30], well_volume_ul=60, dye_stock_um=200,
      temperature_c=45, shake_rpm=1200, incubation_min=10, preheat=False,
    )
    results = await example.main(config, verbose=False, save=False)
    self.assertEqual(list(results["assay1"]), [0, 10, 30])
    means = [sum(v) / len(v) for v in results["assay1"].values()]
    self.assertEqual(means, sorted(means))

  def test_invalid_parameters_are_rejected_before_running(self):
    example = load_example("simple_experiment")
    for bad in (
      {"plates": 5},
      {"dye_volumes_ul": [0, 150], "well_volume_ul": 100},  # more dye than the well holds
      {"dye_volumes_ul": [0, 0]},
      {"dye_volumes_ul": [0, 10, 20, 30, 40, 50], "well_volume_ul": 200},  # buffer runs out
      {"temperature_c": 10},  # below room temperature, no active cooling
      {"shake_rpm": 5000},
    ):
      with self.subTest(bad=bad), self.assertRaises(ValueError):
        example.ExperimentConfig(**bad).validate()

  def test_config_file_and_flags(self):
    example = load_example("simple_experiment")
    path = EXAMPLES / "configs" / "six_point_curve.json"
    args = example.parse_args(["--config", str(path), "--plates", "1", "--rpm", "900"])
    config = example.config_from_args(args)
    config.validate()
    self.assertEqual(config.dye_volumes_ul, [0, 5, 10, 20, 30, 45])  # from the file
    self.assertEqual((config.plates, config.shake_rpm), (1, 900))  # flags win
    self.assertEqual(example.ExperimentConfig.from_dict(json.loads(config.to_json())), config)
    with self.assertRaises(ValueError):
      example.ExperimentConfig.from_dict({"incubation_time": 5})  # typo in a parameter name


class TestExperimentIrBridge(unittest.IsolatedAsyncioTestCase):
  """The IR built from simple_experiment describes what the example actually runs."""

  def setUp(self):
    self.example = load_example("simple_experiment")

  def test_ir_operations_match_the_scheduled_tasks(self):
    from labsim import Simulation
    ex = self.example
    cfg = ex.ExperimentConfig(plates=2)
    experiment = ex.experiment_from_config(cfg)
    role_to_instrument = {"liquid_handler": ex.LH, "plate_mover": ex.LH, "incubation": ex.HS, "reader": ex.READER}
    wc = ex.build_workcell(Simulation(), "plr", cfg.plates)
    for p in (1, 2):
      tasks = ex.plate_job(wc, cfg, p, {})
      ops = [op for op in experiment.operations if op.group == f"P{p}"]
      self.assertEqual(len(ops), len(tasks))
      for op, task in zip(ops, tasks):
        self.assertEqual(role_to_instrument[op.instrument], task.uses[0], f"{op.id} vs {task.name}")
      # Dependencies form the same chain as the job's task order.
      self.assertEqual([op.dependencies[:1] for op in ops[1:]], [[o.id] for o in ops[:-1]])
    self.assertEqual(experiment.operation("preheat").type.value, "heat")

  async def test_running_from_ir_gives_identical_results(self):
    ex = self.example
    cfg = ex.ExperimentConfig.load(EXAMPLES / "configs" / "six_point_curve.json")
    experiment = ex.experiment_from_config(cfg)
    roundtrip = ex.config_from_experiment(json_roundtrip(experiment))
    self.assertEqual(dataclasses.asdict(roundtrip), dataclasses.asdict(cfg))
    direct = await ex.main(cfg, verbose=False, save=False)
    via_ir = await ex.main(roundtrip, verbose=False, save=False)
    self.assertEqual(direct, via_ir)

  def test_cli_accepts_an_experiment_file(self):
    ex = self.example
    experiment = ex.experiment_from_config(ex.ExperimentConfig(plates=3, temperature_c=40.0))
    with tempfile.TemporaryDirectory() as tmp:
      path = pathlib.Path(tmp) / "x.json"
      path.write_text(json.dumps({"format": "labsim.experiment", "experiment": json.loads(experiment.model_dump_json())}))
      cfg = ex.config_from_args(ex.parse_args(["--experiment", str(path), "--rpm", "900"]))
    self.assertEqual((cfg.plates, cfg.temperature_c, cfg.shake_rpm), (3, 40.0, 900))

  def test_hand_edited_experiments_are_not_run_as_the_template(self):
    from labsim.ir import apply_changes
    ex = self.example
    edited, _ = apply_changes(ex.experiment_from_config(ex.ExperimentConfig()),
                              [{"type": "remove_operation", "id": "p1_move_to_reader"}])
    with self.assertRaisesRegex(ValueError, "edited by hand"):
      ex.config_from_experiment(edited)


def json_roundtrip(experiment):
  from labsim.ir import Experiment
  return Experiment.model_validate_json(experiment.model_dump_json())


class TestSerialDilutionExample(unittest.IsolatedAsyncioTestCase):
  async def test_standard_curve_is_linear_and_run_is_deterministic(self):
    example = load_example("serial_dilution_assay")
    first = await example.run(seed=0, verbose=False)
    second = await example.run(seed=0, verbose=False)
    self.assertGreater(first["r2"], 0.999)
    self.assertGreater(first["slope"], 0)
    self.assertEqual(first, second)


if __name__ == "__main__":
  unittest.main()
