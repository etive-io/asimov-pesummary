"""Tests for asimov_pesummary.pesummary."""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, mock_open, patch

# ---------------------------------------------------------------------------
# Mock runtime dependencies that are not available in the dev/CI environment.
# htcondor must be in sys.modules before any asimov import because asimov
# loads all registered pipeline entry-points at import time, and some of
# those plugins (e.g. asimov-datafind) import htcondor at module scope.
# ---------------------------------------------------------------------------
for _mod in ("htcondor", "htcondor2", "otter"):
    sys.modules.setdefault(_mod, MagicMock())

# Mock asimov.pipelines (the entry-point registry) before importing
# asimov_pesummary.  When asimov loads, it discovers all registered
# asimov.pipelines entry-points.  Because asimov_pesummary is one of those
# entry-points, loading it while it is mid-initialisation causes a circular
# import AttributeError.  A pre-populated stub breaks the cycle without
# affecting the module under test.
_stub_pipelines = MagicMock()
_stub_pipelines.known_pipelines = {}
sys.modules.setdefault("asimov.pipelines", _stub_pipelines)

from asimov.analysis import SubjectAnalysis  # noqa: E402
from asimov.pipeline import PipelineException  # noqa: E402
from asimov_pesummary.pesummary import PESummary  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_CONFIG = {
    ("pipelines", "environment"): "/opt/conda/envs/test",
    ("project", "root"): "/project",
    ("general", "webroot"): "public_html",
    ("condor", "user"): "testuser",
    ("condor", "scheduler"): "test-scheduler.ligo.org",
}


def _config_get(section, option, **kwargs):
    return _CONFIG.get((section, option), "")


def make_production(pesummary_meta=None, approximant="IMRPhenomXPHM",
                    min_freq=None, assets=None):
    """Return a MagicMock production with a realistic meta structure.

    Parameters
    ----------
    pesummary_meta : dict, optional
        Extra keys merged into the default ``postprocessing.pesummary`` block.
        To remove a default key use ``del prod.meta[...][...]["key"]`` after
        calling this helper.
    approximant : str
        Waveform approximant name.
    min_freq : dict, optional
        ``{ifo: Hz}`` mapping for ``likelihood.minimum frequency``.
        Defaults to ``{"H1": 20, "L1": 20, "V1": 20}``.
    assets : dict, optional
        Overrides for the dict returned by ``_previous_assets()``.
    """
    production = MagicMock()
    production.name = "Prod0"
    production.category = "C01_offline"
    production.event.name = "GW150914"
    production.event.repository.directory = "/repo/GW150914"
    production.event.repository.find_prods.return_value = ["C01_offline/Prod0.ini"]
    production.event.work_dir = "/working/GW150914/Prod0"

    base_pesummary = {
        "accounting group": "ligo.dev.o4.cbc.pe.lalinference",
        "multiprocess": 4,
    }
    if pesummary_meta is not None:
        base_pesummary.update(pesummary_meta)

    production.meta = {
        "waveform": {
            "approximant": approximant,
            "reference frequency": 20,
        },
        "likelihood": {
            "minimum frequency": min_freq or {"H1": 20, "L1": 20, "V1": 20},
        },
        "postprocessing": {
            "pesummary": base_pesummary,
        },
    }

    default_assets = {
        "samples": "/path/to/posterior_samples.hdf5",
        "psds": {"H1": "/path/H1.psd", "L1": "/path/L1.psd"},
        "calibration": {},
    }
    if assets is not None:
        default_assets.update(assets)
    production._previous_assets.return_value = default_assets

    return production


def make_dependency(name, approximant="IMRPhenomXPHM", min_freq=None,
                     reference_frequency=20, samples=None, psds=None,
                     calibration=None, category="C01_offline"):
    """Return a MagicMock source analysis for a SubjectAnalysis to combine.

    Mirrors what a real upstream production (e.g. a FakeCBCPipeline/bilby
    production) looks like from PESummary's point of view: it has a name,
    category, waveform meta, and a pipeline whose ``collect_assets()``
    advertises its samples/PSDs/calibration.
    """
    dependency = MagicMock()
    dependency.name = name
    dependency.category = category
    dependency.event.repository.directory = "/repo/GW150914"
    dependency.event.repository.find_prods.return_value = [f"{category}/{name}.ini"]
    dependency.meta = {
        "waveform": {
            "approximant": approximant,
            "reference frequency": reference_frequency,
        },
        "likelihood": {
            "minimum frequency": min_freq or {"H1": 20, "L1": 20},
        },
    }
    dependency.pipeline.collect_assets.return_value = {
        "samples": samples if samples is not None else f"/path/to/{name}.h5",
        "psds": psds if psds is not None else {"H1": f"/path/{name}_H1.psd"},
        "calibration": calibration if calibration is not None else {},
    }
    return dependency


def make_subject_analysis(pesummary_meta=None, analyses=None,
                           resolved_dependencies=None):
    """Return a MagicMock SubjectAnalysis production combining several
    dependency analyses (see ``make_dependency``).

    Uses the ``__class__`` trick rather than ``MagicMock(spec=...)`` because
    ``SubjectAnalysis`` sets most of its interesting attributes (``name``,
    ``event``, ``analyses``, ``meta``) as plain instance attributes in
    ``__init__`` rather than class-level descriptors, which a class-spec'd
    mock wouldn't know about.
    """
    production = MagicMock()
    production.__class__ = SubjectAnalysis
    production.name = "CombinedPESummary"
    production.category = "subject_analyses"
    production.event.name = "GW150914"
    production.event.work_dir = "/working/GW150914/CombinedPESummary"

    base_pesummary = {
        "accounting group": "ligo.dev.o4.cbc.pe.lalinference",
        "multiprocess": 4,
    }
    if pesummary_meta is not None:
        base_pesummary.update(pesummary_meta)
    production.meta = {"postprocessing": {"pesummary": base_pesummary}}

    production.analyses = (
        analyses if analyses is not None
        else [make_dependency("Bilby1"), make_dependency("Bilby2")]
    )
    production.resolved_dependencies = resolved_dependencies

    return production


# ---------------------------------------------------------------------------
# TestPESummaryInit
# ---------------------------------------------------------------------------

class TestPESummaryInit(unittest.TestCase):

    def setUp(self):
        self.production = make_production()

    def test_production_attribute(self):
        pipeline = PESummary(self.production)
        self.assertIs(pipeline.production, self.production)

    def test_category_defaults_to_production_category(self):
        pipeline = PESummary(self.production)
        self.assertEqual(pipeline.category, self.production.category)

    def test_category_can_be_overridden(self):
        pipeline = PESummary(self.production, category="C02_online")
        self.assertEqual(pipeline.category, "C02_online")

    def test_subject_set_to_production_event(self):
        pipeline = PESummary(self.production)
        self.assertIs(pipeline.subject, self.production.event)

    def test_meta_extracted_from_production(self):
        pipeline = PESummary(self.production)
        self.assertEqual(
            pipeline.meta,
            self.production.meta["postprocessing"]["pesummary"],
        )

    def test_logger_set(self):
        pipeline = PESummary(self.production)
        self.assertIsNotNone(pipeline.logger)

    def test_build_dag_exists_and_is_a_noop(self):
        """asimov's `manage build submit` CLI unconditionally calls
        `pipe.build_dag(dryrun=...)` on every pipeline before `submit_dag`,
        regardless of whether the pipeline has any real build step. Without
        this method the CLI crashes with an uncaught AttributeError."""
        pipeline = PESummary(self.production)
        pipeline.build_dag(dryrun=True)
        pipeline.build_dag(dryrun=False)

    def test_config_template_is_an_existing_file(self):
        """asimov's `manage build` CLI unconditionally calls
        `production.make_config()`, which checks `hasattr(pipeline,
        "config_template")` and, if absent, falls back to looking for a
        `pesummary.ini` template inside asimov core's own package -- which
        doesn't exist there any more, since PESummary moved out of core into
        this plugin. Without a `config_template` of our own, that fallback
        raises `jinja2.exceptions.TemplateNotFound`."""
        pipeline = PESummary(self.production)
        self.assertTrue(hasattr(pipeline, "config_template"))
        self.assertTrue(os.path.isfile(pipeline.config_template))

    def test_config_template_renders_via_liquid(self):
        """Reproduces the exact rendering asimov's `Analysis.make_config()`
        performs, so a change to the template that breaks rendering (rather
        than just removing the file) is caught too."""
        from liquid.liquid import Liquid

        pipeline = PESummary(self.production)
        liq = Liquid(pipeline.config_template)
        rendered = liq.render(
            production=self.production,
            analysis=self.production,
            pipeline=pipeline,
            config=_CONFIG,
        )
        self.assertIn(self.production.name, rendered)

    def test_is_subject_analysis_false_for_regular_production(self):
        pipeline = PESummary(self.production)
        self.assertFalse(pipeline.is_subject_analysis)

    def test_is_subject_analysis_true_for_subject_analysis(self):
        pipeline = PESummary(make_subject_analysis())
        self.assertTrue(pipeline.is_subject_analysis)


# ---------------------------------------------------------------------------
# TestPESummaryResults
# ---------------------------------------------------------------------------

class TestPESummaryResults(unittest.TestCase):

    def setUp(self):
        self.production = make_production()
        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get
        self.addCleanup(patch.stopall)
        self.pipeline = PESummary(self.production)

    def test_returns_dict(self):
        self.assertIsInstance(self.pipeline.results(), dict)

    def test_returns_metafile_key(self):
        self.assertIn("metafile", self.pipeline.results())

    def test_metafile_path_includes_event_name(self):
        self.assertIn("GW150914", self.pipeline.results()["metafile"])

    def test_metafile_path_includes_production_name(self):
        self.assertIn("Prod0", self.pipeline.results()["metafile"])

    def test_metafile_path_includes_pesummary_subdir(self):
        self.assertIn("pesummary", self.pipeline.results()["metafile"])

    def test_metafile_is_h5_file(self):
        self.assertTrue(self.pipeline.results()["metafile"].endswith(".h5"))

    def test_metafile_path_structure(self):
        expected = os.path.join(
            "/project", "public_html", "GW150914", "Prod0",
            "pesummary", "samples", "posterior_samples.h5",
        )
        self.assertEqual(self.pipeline.results()["metafile"], expected)


# ---------------------------------------------------------------------------
# TestPESummaryDetectCompletion
# ---------------------------------------------------------------------------

class TestPESummaryDetectCompletion(unittest.TestCase):
    """Regression tests for detect_completion().

    The base Pipeline.detect_completion() is an unconditional no-op, so
    without an override here, asimov monitor's no-job-id branch
    (_handle_no_condor_job) can never detect that a PESummary production's
    own job has finished once its HTCondor job id is no longer tracked --
    it just logs "is stuck; attempting a rescue" forever, regardless of how
    long the actual, correct posterior_samples.h5 has already existed on
    disk. This was confirmed directly in a real end-to-end run: the file
    was written and independently verified readable several seconds before
    the very first "stuck; attempting a rescue" log line.
    """

    def setUp(self):
        self.production = make_production()
        self.pipeline = PESummary(self.production)

    def test_delegates_to_detect_completion_processing_when_true(self):
        with patch.object(
            self.pipeline, "detect_completion_processing", return_value=True
        ):
            self.assertTrue(self.pipeline.detect_completion())

    def test_delegates_to_detect_completion_processing_when_false(self):
        with patch.object(
            self.pipeline, "detect_completion_processing", return_value=False
        ):
            self.assertFalse(self.pipeline.detect_completion())

    def test_is_not_the_base_no_op(self):
        """The base Pipeline.detect_completion() is `pass`, i.e. always
        `None` (falsy) -- assert this class actually overrides it, rather
        than merely happening to return a falsy value for other reasons."""
        from asimov.pipeline import Pipeline

        self.assertIsNot(
            PESummary.detect_completion, Pipeline.detect_completion
        )


# ---------------------------------------------------------------------------
# TestPESummaryDetectCompletionPendingChain
#
# A remove-only refresh or rename_analysis() defers updating
# resolved_dependencies until detect_completion() sees the chained job's
# own completion marker (see _submit_chain's completion_marker) -- since
# core's detect_completion_processing() only checks that *expected* labels
# are present, not that anything unexpected is absent, so an untouched,
# pre-operation metafile could otherwise look "complete" immediately.
# ---------------------------------------------------------------------------

class TestPESummaryDetectCompletionPendingChain(unittest.TestCase):

    def setUp(self):
        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get
        self.mock_exists = patch("asimov_pesummary.pesummary.os.path.exists").start()
        self.addCleanup(patch.stopall)

    def _marker(self, pipeline):
        return pipeline._chain_completion_marker()

    def test_no_pending_chain_delegates_to_processing_check(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        pipeline = PESummary(production)
        with patch.object(
            pipeline, "detect_completion_processing", return_value=True
        ) as mocked:
            self.assertTrue(pipeline.detect_completion())
            mocked.assert_called_once()

    def test_pending_chain_marker_absent_returns_false(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        production.meta["pesummary_pending_chain_labels"] = ["Bilby1"]
        pipeline = PESummary(production)
        self.mock_exists.return_value = False
        with patch.object(pipeline, "detect_completion_processing") as mocked:
            self.assertFalse(pipeline.detect_completion())
            mocked.assert_not_called()

    def test_pending_chain_marker_absent_does_not_touch_resolved_dependencies(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        production.meta["pesummary_pending_chain_labels"] = ["Bilby1"]
        pipeline = PESummary(production)
        self.mock_exists.return_value = False
        pipeline.detect_completion()
        self.assertEqual(production.resolved_dependencies, ["Bilby1", "Bilby2"])
        self.assertEqual(production.meta["pesummary_pending_chain_labels"], ["Bilby1"])

    def test_pending_chain_marker_present_finalizes_resolved_dependencies(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        production.meta["pesummary_pending_chain_labels"] = ["Bilby1"]
        pipeline = PESummary(production)
        self.mock_exists.return_value = True
        with patch.object(
            pipeline, "detect_completion_processing", return_value=True
        ):
            self.assertTrue(pipeline.detect_completion())
        self.assertEqual(production.resolved_dependencies, ["Bilby1"])

    def test_pending_chain_marker_present_clears_pending_marker(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        production.meta["pesummary_pending_chain_labels"] = ["Bilby1"]
        pipeline = PESummary(production)
        self.mock_exists.return_value = True
        with patch.object(pipeline, "detect_completion_processing", return_value=True):
            pipeline.detect_completion()
        self.assertNotIn("pesummary_pending_chain_labels", production.meta)

    def test_pending_chain_marker_present_still_defers_to_processing_check(self):
        # The marker only proves the chain ran; core's own file/HDF5 check
        # still gets the final say.
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        production.meta["pesummary_pending_chain_labels"] = ["Bilby1"]
        pipeline = PESummary(production)
        self.mock_exists.return_value = True
        with patch.object(
            pipeline, "detect_completion_processing", return_value=False
        ):
            self.assertFalse(pipeline.detect_completion())

    def test_non_subject_analysis_ignores_pending_chain_machinery(self):
        production = make_production()
        pipeline = PESummary(production)
        self.mock_exists.return_value = False
        with patch.object(
            pipeline, "detect_completion_processing", return_value=True
        ) as mocked:
            self.assertTrue(pipeline.detect_completion())
            mocked.assert_called_once()

    def test_marker_path_is_under_webdir(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        pipeline = PESummary(production)
        self.assertEqual(
            self._marker(pipeline),
            os.path.join(
                "/project", "public_html", "GW150914", "CombinedPESummary",
                "pesummary", ".pesummary_chain_complete",
            ),
        )


# ---------------------------------------------------------------------------
# TestPESummarySubmitDagCommand
#
# All tests in this class run submit_dag(dryrun=True) and inspect the command
# written to the pesummary.sh bash file.
# ---------------------------------------------------------------------------

class TestPESummarySubmitDagCommand(unittest.TestCase):

    def setUp(self):
        self.production = make_production()

        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get

        self.mock_utils = patch("asimov_pesummary.pesummary.utils").start()

        self._open = mock_open()
        patch("builtins.open", self._open).start()

        self.addCleanup(patch.stopall)

    def _run(self, production=None):
        """Run submit_dag(dryrun=True) and return the written bash-file content."""
        pipeline = PESummary(production or self.production)
        pipeline.submit_dag(dryrun=True)
        handle = self._open.return_value.__enter__.return_value
        return handle.write.call_args[0][0]

    def _parts(self, production=None):
        return self._run(production).split()

    def _has(self, flag, production=None):
        return flag in self._parts(production)

    def _value(self, flag, production=None):
        parts = self._parts(production)
        return parts[parts.index(flag) + 1]

    # --- Core return value ---

    def test_dryrun_returns_zero(self):
        pipeline = PESummary(self.production)
        self.assertEqual(pipeline.submit_dag(dryrun=True), 0)

    # --- Always-present flags ---

    def test_gw_flag_present(self):
        self.assertTrue(self._has("--gw"))

    def test_webdir_flag_present(self):
        self.assertTrue(self._has("--webdir"))

    def test_webdir_includes_event_name(self):
        self.assertIn("GW150914", self._value("--webdir"))

    def test_webdir_includes_production_name(self):
        self.assertIn("Prod0", self._value("--webdir"))

    def test_webdir_includes_pesummary(self):
        self.assertIn("pesummary", self._value("--webdir"))

    def test_labels_flag_present(self):
        self.assertTrue(self._has("--labels"))

    def test_labels_value_is_production_name(self):
        self.assertEqual(self._value("--labels"), "Prod0")

    def test_approximant_flag_present(self):
        self.assertTrue(self._has("--approximant"))

    def test_approximant_value(self):
        self.assertEqual(self._value("--approximant"), "IMRPhenomXPHM")

    def test_f_low_flag_present(self):
        self.assertTrue(self._has("--f_low"))

    def test_f_low_uses_minimum_across_ifos(self):
        prod = make_production(min_freq={"H1": 16, "L1": 20, "V1": 32})
        self.assertEqual(self._value("--f_low", prod), "16")

    def test_f_ref_flag_present(self):
        self.assertTrue(self._has("--f_ref"))

    def test_f_ref_value(self):
        self.assertEqual(self._value("--f_ref"), "20")

    def test_config_flag_present(self):
        self.assertTrue(self._has("--config"))

    def test_config_value_is_ini_file(self):
        self.assertTrue(self._value("--config").endswith(".ini"))

    def test_samples_flag_present(self):
        self.assertTrue(self._has("--samples"))

    def test_samples_value(self):
        self.assertEqual(self._value("--samples"), "/path/to/posterior_samples.hdf5")

    def test_samples_list_from_upstream_uses_first_entry(self):
        """Not every upstream pipeline returns a scalar path from
        `collect_assets()["samples"]` -- e.g. bilby_pipe's `Bilby` builds it
        from `glob.glob(...)`, which returns a list even when there's only
        one match. Passing that list straight through to the command used to
        blow up `" ".join(command)` with a `TypeError` once the command was
        assembled into the submission script."""
        production = make_production(
            assets={"samples": ["/path/to/result_0.hdf5", "/path/to/result_1.hdf5"]}
        )
        self.assertEqual(self._value("--samples", production), "/path/to/result_0.hdf5")

    def test_no_samples_raises_pipeline_exception(self):
        production = make_production(assets={"samples": None})
        with self.assertRaises(PipelineException):
            self._run(production)

    def test_missing_waveform_meta_raises_pipeline_exception(self):
        production = make_production()
        del production.meta["waveform"]["approximant"]
        with self.assertRaises(PipelineException):
            self._run(production)

    def test_missing_waveform_meta_entirely_raises_pipeline_exception(self):
        production = make_production()
        del production.meta["waveform"]
        with self.assertRaises(PipelineException):
            self._run(production)

    def test_missing_likelihood_meta_raises_pipeline_exception(self):
        production = make_production()
        del production.meta["likelihood"]["minimum frequency"]
        with self.assertRaises(PipelineException):
            self._run(production)

    def test_missing_likelihood_meta_entirely_raises_pipeline_exception(self):
        production = make_production()
        del production.meta["likelihood"]
        with self.assertRaises(PipelineException):
            self._run(production)

    # --- Config inherited from the upstream analysis ---

    def _production_with_upstream(self, upstream_approximant="IMRPhenomXP_NRTidalv3"):
        """A production that sets no waveform/likelihood meta of its own but
        ``needs`` an upstream analysis which does."""
        production = make_production()
        production.meta.pop("waveform")
        production.meta.pop("likelihood")
        upstream = make_dependency("Bilby1", approximant=upstream_approximant,
                                   min_freq={"H1": 25, "L1": 30})
        production.dependencies = ["Bilby1"]
        production.event.productions = [production, upstream]
        # Config files are looked up by analysis name in the shared repository.
        production.event.repository.find_prods.side_effect = (
            lambda name, category: [f"{category}/{name}.ini"]
        )
        return production

    def test_waveform_inherited_from_upstream_analysis(self):
        production = self._production_with_upstream()
        self.assertEqual(self._value("--approximant", production),
                         "IMRPhenomXP_NRTidalv3")
        self.assertEqual(self._value("--f_ref", production), "20")

    def test_minimum_frequency_inherited_from_upstream_analysis(self):
        production = self._production_with_upstream()
        self.assertEqual(self._value("--f_low", production), "25")

    def test_own_waveform_meta_overrides_upstream(self):
        production = self._production_with_upstream()
        production.meta["waveform"] = {"approximant": "SEOBNRv5PHM"}
        self.assertEqual(self._value("--approximant", production), "SEOBNRv5PHM")
        # Entries it doesn't set itself still come from upstream.
        self.assertEqual(self._value("--f_ref", production), "20")

    def test_config_taken_from_upstream_analysis(self):
        production = self._production_with_upstream()
        self.assertEqual(
            self._value("--config", production),
            "/repo/GW150914/C01_offline/C01_offline/Bilby1.ini",
        )

    def test_config_from_last_upstream_analysis_with_one(self):
        production = self._production_with_upstream()
        production.dependencies = ["Bilby1", "Bilby2"]
        production.event.productions.append(make_dependency("Bilby2"))
        self.assertTrue(self._value("--config", production).endswith("Bilby2.ini"))

    def test_config_skips_upstream_analysis_without_one(self):
        production = self._production_with_upstream()
        production.dependencies = ["Bilby1", "Bilby2"]
        production.event.productions.append(make_dependency("Bilby2"))
        production.event.repository.find_prods.side_effect = (
            lambda name, category: [f"{category}/{name}.ini"] if name == "Bilby1" else []
        )
        self.assertTrue(self._value("--config", production).endswith("Bilby1.ini"))

    def test_config_falls_back_to_own_when_no_upstream(self):
        self.assertTrue(self._value("--config").endswith("Prod0.ini"))

    def _with_psd_analysis(self, production, key="psds",
                           value=None):
        """Chain Bilby1 -> Psd0, where only Psd0 advertises ``key``, as for
        bilby (samples and config only) built from generate-psd."""
        value = value or {"H1": "/path/psd_H1.dat", "L1": "/path/psd_L1.dat"}
        upstream = production.event.productions[1]
        upstream.dependencies = ["Psd0"]
        psd = make_dependency("Psd0")
        psd.dependencies = []
        psd.pipeline.collect_assets.return_value = {key: value}
        upstream.pipeline.collect_assets.return_value = {"samples": "/path/s.h5"}
        production.event.productions.append(psd)
        # Real analyses of one event share the event; the mocks don't.
        upstream.event.productions = production.event.productions
        production._previous_assets.return_value = {"samples": "/path/s.h5"}

    def test_psds_found_further_up_the_chain(self):
        production = self._production_with_upstream()
        self._with_psd_analysis(production)
        self.assertTrue(self._has("--psds", production))
        parts = self._parts(production)
        self.assertIn("H1:/path/psd_H1.dat", parts)
        self.assertIn("L1:/path/psd_L1.dat", parts)

    def test_calibration_found_further_up_the_chain(self):
        production = self._production_with_upstream()
        self._with_psd_analysis(
            production, key="calibration", value={"H1": "/path/cal_H1.txt"}
        )
        self.assertIn("H1:/path/cal_H1.txt", self._parts(production))

    def test_direct_psds_take_precedence_over_further_up(self):
        production = self._production_with_upstream()
        self._with_psd_analysis(production)
        production._previous_assets.return_value = {
            "samples": "/path/s.h5", "psds": {"H1": "/path/direct_H1.dat"}
        }
        parts = self._parts(production)
        self.assertIn("H1:/path/direct_H1.dat", parts)
        self.assertNotIn("H1:/path/psd_H1.dat", parts)

    def test_no_psds_anywhere_omits_flag(self):
        production = self._production_with_upstream()
        production._previous_assets.return_value = {"samples": "/path/s.h5"}
        production.event.productions[1].pipeline.collect_assets.return_value = {}
        self.assertFalse(self._has("--psds", production))

    def test_missing_everywhere_still_raises(self):
        production = self._production_with_upstream()
        production.event.productions[1].meta = {}
        with self.assertRaises(PipelineException):
            self._run(production)

    # --- Multiprocess ---

    def test_multiprocess_flag_present(self):
        self.assertTrue(self._has("--multi_process"))

    def test_multiprocess_value(self):
        self.assertEqual(self._value("--multi_process"), "4")

    def test_multiprocess_required_in_meta(self):
        """submit_dag raises KeyError if multiprocess is absent: it is read
        unconditionally when building the HTCondor submit description."""
        prod = make_production()
        del prod.meta["postprocessing"]["pesummary"]["multiprocess"]
        pipeline = PESummary(prod)
        with self.assertRaises(KeyError):
            pipeline.submit_dag(dryrun=True)

    # --- Optional: cosmology ---

    def test_cosmology_flag_present_when_in_meta(self):
        prod = make_production(pesummary_meta={"cosmology": "Planck15_lal"})
        self.assertTrue(self._has("--cosmology", prod))

    def test_cosmology_value(self):
        prod = make_production(pesummary_meta={"cosmology": "Planck15_lal"})
        self.assertEqual(self._value("--cosmology", prod), "Planck15_lal")

    def test_cosmology_flag_absent_when_not_in_meta(self):
        self.assertFalse(self._has("--cosmology"))

    # --- Optional: redshift ---

    def test_redshift_flag_present_when_in_meta(self):
        prod = make_production(pesummary_meta={"redshift": "exact"})
        self.assertTrue(self._has("--redshift_method", prod))

    def test_redshift_value(self):
        prod = make_production(pesummary_meta={"redshift": "exact"})
        self.assertEqual(self._value("--redshift_method", prod), "exact")

    def test_redshift_flag_absent_when_not_in_meta(self):
        self.assertFalse(self._has("--redshift_method"))

    # --- Optional: skymap samples ---

    def test_skymap_samples_flag_present_when_in_meta(self):
        prod = make_production(pesummary_meta={"skymap samples": 2000})
        self.assertTrue(self._has("--nsamples_for_skymap", prod))

    def test_skymap_samples_value(self):
        prod = make_production(pesummary_meta={"skymap samples": 2000})
        self.assertEqual(self._value("--nsamples_for_skymap", prod), "2000")

    def test_skymap_samples_flag_absent_when_not_in_meta(self):
        self.assertFalse(self._has("--nsamples_for_skymap"))

    # --- Optional: no ligo skymap ---

    def test_no_ligo_skymap_flag_present_when_set(self):
        prod = make_production(pesummary_meta={"no ligo skymap": True})
        self.assertTrue(self._has("--no_ligo_skymap", prod))

    def test_no_ligo_skymap_flag_absent_when_false(self):
        prod = make_production(pesummary_meta={"no ligo skymap": False})
        self.assertFalse(self._has("--no_ligo_skymap", prod))

    def test_no_ligo_skymap_flag_absent_when_not_in_meta(self):
        self.assertFalse(self._has("--no_ligo_skymap"))

    # --- Optional: evolve spins ---

    def test_evolve_spins_forwards_flag_present(self):
        prod = make_production(pesummary_meta={"evolve spins": "forwards"})
        self.assertTrue(self._has("--evolve_spins_forwards", prod))

    def test_evolve_spins_forwards_value(self):
        prod = make_production(pesummary_meta={"evolve spins": "forwards"})
        self.assertEqual(self._value("--evolve_spins_forwards", prod), "True")

    def test_evolve_spins_misspelled_flag_not_emitted(self):
        prod = make_production(pesummary_meta={"evolve spins": "forwards"})
        parts = self._parts(prod)
        self.assertIn("--evolve_spins_forwards", parts)
        self.assertNotIn("--evolve_spins_fowards", parts)

    def test_evolve_spins_backwards_flag_present(self):
        prod = make_production(pesummary_meta={"evolve spins": "backwards"})
        self.assertTrue(self._has("--evolve_spins_backwards", prod))

    def test_evolve_spins_backwards_value(self):
        prod = make_production(pesummary_meta={"evolve spins": "backwards"})
        self.assertEqual(
            self._value("--evolve_spins_backwards", prod), "precession_averaged"
        )

    def test_evolve_spins_both_directions(self):
        prod = make_production(pesummary_meta={"evolve spins": "forwards backwards"})
        parts = self._parts(prod)
        self.assertIn("--evolve_spins_forwards", parts)
        self.assertIn("--evolve_spins_backwards", parts)

    def test_evolve_spins_flags_absent_when_not_in_meta(self):
        parts = self._parts()
        self.assertNotIn("--evolve_spins_forwards", parts)
        self.assertNotIn("--evolve_spins_backwards", parts)

    # --- Optional: NRSur fits ---

    def test_nrsur_fits_flag_for_nrsur_approximant(self):
        prod = make_production(approximant="NRSur7dq4")
        self.assertTrue(self._has("--NRSur_fits", prod))

    def test_nrsur_fits_flag_absent_for_non_nrsur_approximant(self):
        self.assertFalse(self._has("--NRSur_fits"))

    def test_nrsur_detection_is_case_insensitive(self):
        prod = make_production(approximant="nrsur7dq4")
        self.assertTrue(self._has("--NRSur_fits", prod))

    # --- Optional: regenerate posteriors ---

    def test_regenerate_flag_present_when_in_meta(self):
        prod = make_production(pesummary_meta={
            "regenerate": True,
            "regenerate posteriors": ["redshift", "mass_1_source"],
        })
        self.assertTrue(self._has("--regenerate", prod))

    def test_regenerate_flag_absent_when_not_in_meta(self):
        self.assertFalse(self._has("--regenerate"))

    def test_regenerate_false_flag_absent_even_with_posteriors_list(self):
        prod = make_production(pesummary_meta={
            "regenerate": False,
            "regenerate posteriors": ["redshift", "mass_1_source"],
        })
        self.assertFalse(self._has("--regenerate", prod))

    def test_regenerate_true_without_posteriors_raises(self):
        prod = make_production(pesummary_meta={"regenerate": True})
        pipeline = PESummary(prod)
        with self.assertRaises(PipelineException):
            pipeline.submit_dag(dryrun=True)

    def test_regenerate_true_with_empty_posteriors_raises(self):
        prod = make_production(pesummary_meta={
            "regenerate": True,
            "regenerate posteriors": [],
        })
        pipeline = PESummary(prod)
        with self.assertRaises(PipelineException):
            pipeline.submit_dag(dryrun=True)

    # --- Optional: calculate precessing SNR ---

    def test_calculate_precessing_snr_flag_present(self):
        prod = make_production(pesummary_meta={"calculate": ["precessing snr"]})
        self.assertTrue(self._has("--calculate_precessing_snr", prod))

    def test_calculate_precessing_snr_flag_absent_by_default(self):
        self.assertFalse(self._has("--calculate_precessing_snr"))

    def test_calculate_precessing_snr_absent_when_not_in_calculate_list(self):
        prod = make_production(pesummary_meta={"calculate": ["something_else"]})
        self.assertFalse(self._has("--calculate_precessing_snr", prod))

    # --- PSDs ---

    def test_psds_flag_present_when_psds_exist(self):
        self.assertTrue(self._has("--psds"))

    def test_psds_flag_absent_when_no_psds(self):
        prod = make_production(assets={"psds": {}})
        self.assertFalse(self._has("--psds", prod))

    def test_psd_ifo_entries_present(self):
        parts = self._parts()
        ifo_entries = [p for p in parts if p.startswith(("H1:", "L1:"))]
        self.assertEqual(len(ifo_entries), 2)

    # --- Calibration envelopes ---

    def test_calibration_flag_present_when_cals_exist(self):
        prod = make_production(assets={
            "calibration": {"H1": "/path/H1_cal.txt", "L1": "/path/L1_cal.txt"},
        })
        self.assertTrue(self._has("--calibration", prod))

    def test_calibration_flag_absent_when_no_cals(self):
        # Default production has an empty calibration dict.
        self.assertFalse(self._has("--calibration"))

    def test_calibration_ifo_entries_present(self):
        prod = make_production(assets={
            "calibration": {"H1": "/path/H1_cal.txt", "L1": "/path/L1_cal.txt"},
        })
        parts = self._parts(prod)
        cal_entries = [p for p in parts if p.startswith(("H1:", "L1:"))]
        # Should have both PSD entries and calibration entries (2 each)
        self.assertGreaterEqual(len(cal_entries), 2)


# ---------------------------------------------------------------------------
# TestPESummaryBashFile
# ---------------------------------------------------------------------------

class TestPESummaryBashFile(unittest.TestCase):

    def setUp(self):
        self.production = make_production()

        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get

        self.mock_utils = patch("asimov_pesummary.pesummary.utils").start()

        self._open = mock_open()
        patch("builtins.open", self._open).start()

        self.addCleanup(patch.stopall)
        self.pipeline = PESummary(self.production)

    def test_bash_file_opened_for_writing(self):
        self.pipeline.submit_dag(dryrun=True)
        self._open.assert_called_with("pesummary.sh", "w")

    def test_bash_file_content_written(self):
        self.pipeline.submit_dag(dryrun=True)
        handle = self._open.return_value.__enter__.return_value
        handle.write.assert_called_once()

    def test_bash_file_starts_with_executable(self):
        self.pipeline.submit_dag(dryrun=True)
        handle = self._open.return_value.__enter__.return_value
        written = handle.write.call_args[0][0]
        self.assertTrue(written.startswith(self.pipeline.executable))

    def test_bash_file_written_in_work_directory(self):
        self.pipeline.submit_dag(dryrun=True)
        self.mock_utils.set_directory.assert_called_with(
            self.production.event.work_dir
        )

    def test_bash_file_written_in_production_rundir_when_set(self):
        self.production.rundir = "/working/GW150914/Prod0/rundir"
        with patch("asimov_pesummary.pesummary.os.makedirs") as makedirs:
            self.pipeline.submit_dag(dryrun=True)
        makedirs.assert_called_with("/working/GW150914/Prod0/rundir", exist_ok=True)
        self.mock_utils.set_directory.assert_called_with(
            "/working/GW150914/Prod0/rundir"
        )

    def test_condor_files_written_in_production_rundir_when_set(self):
        self.production.rundir = "/working/GW150914/Prod0/rundir"
        with patch("asimov_pesummary.pesummary.os.makedirs"):
            description = self.pipeline._submit_description()
        for key, name in (("output", "out"), ("error", "err"), ("log", "log")):
            self.assertEqual(
                description[key], f"/working/GW150914/Prod0/rundir/pesummary.{name}"
            )

    def test_productions_of_one_event_get_separate_job_files(self):
        other = make_production()
        other.name = "Prod1"
        other.rundir = "/working/GW150914/Prod1"
        self.production.rundir = "/working/GW150914/Prod0"
        with patch("asimov_pesummary.pesummary.os.makedirs"):
            first = PESummary(self.production)._submit_description()
            second = PESummary(other)._submit_description()
        self.assertNotEqual(first["log"], second["log"])


# ---------------------------------------------------------------------------
# TestPESummaryHTCondorSubmit
# ---------------------------------------------------------------------------

class TestPESummaryContainer(unittest.TestCase):
    """``container``, on the local pool and on the OSG."""

    IMAGE = "osdf:///igwn/cit/staging/someone/pesummary.sif"

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory)
        files = {}
        for name in ("config.ini", "samples.hdf5", "H1.dat", "L1.dat"):
            files[name] = os.path.join(self.directory, "upstream", name)
            os.makedirs(os.path.dirname(files[name]), exist_ok=True)
            with open(files[name], "w") as handle:
                handle.write(name)
        self.files = files
        values = dict(_CONFIG)
        values[("project", "root")] = os.path.join(self.directory, "project")
        patcher = patch(
            "asimov_pesummary.pesummary.config.get",
            side_effect=lambda s, o, **kw: values.get((s, o), kw.get("fallback", "")),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        credentials = patch("asimov_pesummary.pesummary.issue_credentials")
        self.credentials = credentials.start()
        self.addCleanup(credentials.stop)

    def pipeline(self, **settings):
        production = make_production(pesummary_meta=settings)
        production.rundir = os.path.join(self.directory, "run")
        pipeline = PESummary(production)
        pipeline._scheduler = MagicMock()
        pipeline._scheduler.submit.return_value = 7
        return pipeline

    def command(self, pipeline):
        return [
            "--webdir", pipeline._webdir(), "--labels", "Prod0", "--gw",
            "--config", self.files["config.ini"],
            "--samples", self.files["samples.hdf5"],
            "--psds", f"H1:{self.files['H1.dat']}", f"L1:{self.files['L1.dat']}",
        ]

    def submit(self, pipeline, call):
        with patch("asimov_pesummary.pesummary.create_job_from_dict",
                   side_effect=dict):
            self.assertEqual(call(), 7)
        return pipeline._scheduler.submit.call_args[0][0]

    def script(self):
        with open(os.path.join(self.directory, "run", "pesummary.sh")) as handle:
            return handle.read()

    def test_nothing_refers_to_the_submit_host(self):
        pipeline = self.pipeline(container=self.IMAGE, **{"base url": "https://x/y"})
        command = self.command(pipeline)
        description = self.submit(pipeline, lambda: pipeline._submit(command, False))
        script = self.script()
        self.assertNotIn(self.directory, script)
        self.assertIn("summarypages --webdir pesummary", script)
        self.assertIn("--psds H1:inputs/H1.dat L1:inputs/L1.dat", script)
        self.assertIn("--baseurl https://x/y", script)
        self.assertEqual(description["MY.SingularityImage"], '"./pesummary.sif"')
        self.assertEqual(
            description["transfer_input_files"],
            f"{self.IMAGE},{os.path.join(self.directory, 'run', 'inputs')}",
        )
        self.assertEqual(description["transfer_output_files"], "pesummary")
        self.assertEqual(description["initialdir"],
                         os.path.dirname(pipeline._webdir()))
        self.assertNotIn("getenv", description)

    def test_script_runs_in_a_bare_directory(self):
        pipeline = self.pipeline(container=self.IMAGE)
        command = self.command(pipeline)
        self.submit(pipeline, lambda: pipeline._submit(command, False))
        scratch = os.path.join(self.directory, "scratch")
        os.makedirs(os.path.join(scratch, "bin"))
        shutil.copy(os.path.join(self.directory, "run", "pesummary.sh"), scratch)
        shutil.copytree(os.path.join(self.directory, "run", "inputs"),
                        os.path.join(scratch, "inputs"))
        stand_in = os.path.join(scratch, "bin", "summarypages")
        with open(stand_in, "w") as handle:
            handle.write("#!/bin/bash\ntest -f inputs/samples.hdf5 && "
                         "touch pesummary/home.html\n")
        os.chmod(stand_in, 0o755)
        environment = dict(os.environ,
                           PATH=f"{scratch}/bin:{os.environ['PATH']}")
        subprocess.run(["./pesummary.sh"], cwd=scratch, env=environment, check=True)
        self.assertTrue(os.path.exists(os.path.join(scratch, "pesummary", "home.html")))

    def test_chain_sends_the_published_pages(self):
        pipeline = self.pipeline(container=self.IMAGE)
        webdir = pipeline._webdir()
        metafile = os.path.join(webdir, "samples", "posterior_samples.h5")
        marker = os.path.join(webdir, ".pesummary_chain_complete")
        steps = [
            (pipeline.modify_executable,
             ["--samples", metafile, "--webdir", webdir, "--remove_label", "a"]),
            (pipeline.executable, ["--webdir", webdir, "--samples", metafile]),
        ]
        description = self.submit(
            pipeline, lambda: pipeline._submit_chain(steps, False, marker)
        )
        script = self.script()
        self.assertIn("summarymodify --samples pesummary/samples/posterior_samples.h5",
                      script)
        self.assertIn("touch pesummary/.pesummary_chain_complete", script)
        self.assertEqual(script.count("--baseurl"), 1)
        self.assertIn(webdir, description["transfer_input_files"].split(","))

    def test_credentials_are_requested(self):
        pipeline = self.pipeline(container=self.IMAGE)
        command = self.command(pipeline)
        self.submit(pipeline, lambda: pipeline._submit(command, False))
        description = self.credentials.call_args[0][0]
        self.assertEqual(description["use_oauth_services"], "scitokens")

        self.credentials.side_effect = RuntimeError("authorise at https://x/y")
        with self.assertRaisesRegex(PipelineException, "https://x/y"):
            pipeline._submit(command, False)

    def test_missing_input(self):
        pipeline = self.pipeline(container=self.IMAGE)
        with self.assertRaisesRegex(PipelineException, "/nowhere/x.h5"):
            pipeline._submit(["--samples", "/nowhere/x.h5"], False)

    def test_scheduler_section_is_read(self):
        pipeline = self.pipeline()
        pipeline.production.meta["scheduler"] = {
            "container": self.IMAGE, "osg": True,
            "analysis executable": "bilby_pipe_analysis",
        }
        command = self.command(pipeline)
        description = self.submit(pipeline, lambda: pipeline._submit(command, False))
        self.assertNotIn("MY.DESIRED_Sites", description)
        self.assertNotIn("bilby_pipe_analysis", self.script())

    def test_osg_needs_a_container(self):
        pipeline = self.pipeline(osg=True)
        with self.assertRaisesRegex(PipelineException, "needs"):
            pipeline._submit_description()

    def test_without_a_container_no_blanket_getenv(self):
        description = self.pipeline()._submit_description()
        self.assertNotEqual(description["getenv"], "true")
        self.assertIn("PATH", description["getenv"])


class TestPESummaryHTCondorSubmit(unittest.TestCase):
    """Exercises submit_dag's use of the asimov 0.7 scheduler interface
    (self.scheduler.submit(...)), rather than the hand-rolled htcondor2
    Submit/Schedd/transaction calls this used to make directly. The
    scheduler is mocked; ``_submitted_job`` decodes what was passed to
    ``scheduler.submit`` back into an HTCondor-style dict via
    ``JobDescription.to_htcondor()`` so the assertions below stay close to
    the original submit-description shape.
    """

    def setUp(self):
        self.production = make_production()

        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get

        self.mock_utils = patch("asimov_pesummary.pesummary.utils").start()

        self._open = mock_open()
        patch("builtins.open", self._open).start()

        self.addCleanup(patch.stopall)
        self.pipeline = PESummary(self.production)
        self.mock_scheduler = MagicMock()
        self.mock_scheduler.submit.return_value = 42
        self.pipeline._scheduler = self.mock_scheduler

    def _submitted_job(self):
        job = self.mock_scheduler.submit.call_args[0][0]
        return job.to_htcondor()

    def test_dryrun_does_not_call_scheduler_submit(self):
        self.pipeline.submit_dag(dryrun=True)
        self.mock_scheduler.submit.assert_not_called()

    def test_dryrun_returns_zero(self):
        self.assertEqual(self.pipeline.submit_dag(dryrun=True), 0)

    def test_scheduler_submit_called_on_live_run(self):
        self.pipeline.submit_dag(dryrun=False)
        self.mock_scheduler.submit.assert_called_once()

    def test_submit_description_contains_executable(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertIn("executable", desc)

    def test_submit_description_contains_arguments(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertIn("arguments", desc)

    def test_submit_description_request_cpus(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertEqual(desc["request_cpus"], 4)

    def test_submit_description_accounting_group(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertEqual(
            desc["accounting_group"], "ligo.dev.o4.cbc.pe.lalinference"
        )

    def test_submit_description_accounting_group_user(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertEqual(desc["accounting_group_user"], "testuser")

    def test_no_accounting_group_when_absent(self):
        prod = make_production()
        del prod.meta["postprocessing"]["pesummary"]["accounting group"]
        pipeline = PESummary(prod)
        pipeline._scheduler = self.mock_scheduler
        pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertNotIn("accounting_group", desc)
        self.assertNotIn("accounting_group_user", desc)

    def test_returns_cluster_id(self):
        self.mock_scheduler.submit.return_value = 99
        result = self.pipeline.submit_dag(dryrun=False)
        self.assertEqual(result, 99)

    def test_submit_description_batch_name_includes_event(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertIn("GW150914", desc["batch_name"])

    def test_submit_description_batch_name_includes_production(self):
        self.pipeline.submit_dag(dryrun=False)
        desc = self._submitted_job()
        self.assertIn("Prod0", desc["batch_name"])


# ---------------------------------------------------------------------------
# TestPESummarySubjectAnalysis
#
# Exercises the SubjectAnalysis (combine multiple productions) submission
# path: a full combine on the first run, an incremental
# `summarypages --add_to_existing` run that only adds newly-resolved
# analyses to an already-published page, and a fallback to a full rebuild
# if an analysis was removed from the resolved set (summarypages can't
# retract a label from an existing page in place).
# ---------------------------------------------------------------------------

class TestPESummarySubjectAnalysis(unittest.TestCase):

    def setUp(self):
        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get

        self.mock_utils = patch("asimov_pesummary.pesummary.utils").start()

        self.mock_exists = patch("asimov_pesummary.pesummary.os.path.exists").start()
        self.mock_exists.return_value = False

        self._open = mock_open()
        patch("builtins.open", self._open).start()

        self.addCleanup(patch.stopall)

    def _raw(self, production):
        """Run submit_dag(dryrun=True) once and return the raw written text
        (unsplit -- use this when whitespace/quoting inside a token
        matters). See ``_parts`` for the naively-tokenised counterpart.
        """
        pipeline = PESummary(production)
        pipeline.submit_dag(dryrun=True)
        handle = self._open.return_value.__enter__.return_value
        return handle.write.call_args[0][0]

    def _parts(self, production):
        """Run submit_dag(dryrun=True) once and return the written command,
        split into tokens. ``submit_dag`` mutates
        ``production.resolved_dependencies`` as a side effect, so (unlike
        the single-analysis tests above) this must only be called once per
        production -- reuse the returned list for every assertion in a
        test rather than calling this again for the same production.
        """
        return self._raw(production).split()

    @staticmethod
    def _has(flag, parts):
        return flag in parts

    @staticmethod
    def _values_after(flag, count, parts):
        """Return the `count` tokens immediately following `flag`."""
        i = parts.index(flag)
        return parts[i + 1:i + 1 + count]

    def test_psds_found_further_up_the_chain_of_a_source_analysis(self):
        """bilby advertises only samples and config; its PSDs come from the
        analysis it was built from."""
        bilby = make_dependency("Bilby1", psds={})
        psd = make_dependency("Psd0")
        psd.dependencies = []
        psd.pipeline.collect_assets.return_value = {
            "psds": {"H1": "/path/psd_H1.dat"}
        }
        bilby.dependencies = ["Psd0"]
        bilby.event.productions = [bilby, psd]
        parts = self._parts(make_subject_analysis(analyses=[bilby]))
        self.assertTrue(self._has("--psds", parts))
        self.assertIn("H1:/path/psd_H1.dat", parts)

    # --- Validation ---

    def test_no_source_analyses_raises(self):
        production = make_subject_analysis(analyses=[])
        pipeline = PESummary(production)
        with self.assertRaises(PipelineException):
            pipeline.submit_dag(dryrun=True)

    def test_missing_waveform_config_raises(self):
        bad = make_dependency("BadRun")
        del bad.meta["waveform"]["reference frequency"]
        production = make_subject_analysis(analyses=[bad])
        pipeline = PESummary(production)
        with self.assertRaises(PipelineException) as ctx:
            pipeline.submit_dag(dryrun=True)
        self.assertIn("BadRun", str(ctx.exception))

    def test_missing_likelihood_config_raises(self):
        bad = make_dependency("BadRun")
        del bad.meta["likelihood"]["minimum frequency"]
        production = make_subject_analysis(analyses=[bad])
        pipeline = PESummary(production)
        with self.assertRaises(PipelineException) as ctx:
            pipeline.submit_dag(dryrun=True)
        self.assertIn("BadRun", str(ctx.exception))

    def test_dependency_with_no_samples_is_skipped(self):
        no_samples = make_dependency("Empty")
        no_samples.pipeline.collect_assets.return_value["samples"] = None
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1"), no_samples]
        )
        labels = self._values_after("--labels", 1, self._parts(production))
        self.assertEqual(labels, ["Bilby1"])

    def test_skipped_dependency_not_in_resolved_dependencies(self):
        # A dependency skipped for lack of samples must stay unresolved:
        # otherwise it would never look "new" on a later refresh once its
        # samples do appear, and detect_completion_processing() would
        # expect an HDF5 group for it that was never actually written.
        no_samples = make_dependency("Empty")
        no_samples.pipeline.collect_assets.return_value["samples"] = None
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1"), no_samples]
        )
        self._parts(production)
        self.assertEqual(production.resolved_dependencies, ["Bilby1"])

    # --- Full combine (first run) ---

    def test_full_combine_includes_all_labels(self):
        parts = self._parts(make_subject_analysis())
        labels = self._values_after("--labels", 2, parts)
        self.assertEqual(set(labels), {"Bilby1", "Bilby2"})

    def test_full_combine_does_not_use_add_to_existing(self):
        parts = self._parts(make_subject_analysis())
        self.assertFalse(self._has("--add_to_existing", parts))
        self.assertFalse(self._has("--existing_webdir", parts))

    def test_full_combine_includes_all_samples(self):
        parts = self._parts(make_subject_analysis())
        samples = self._values_after("--samples", 2, parts)
        self.assertEqual(set(samples), {"/path/to/Bilby1.h5", "/path/to/Bilby2.h5"})

    def test_full_combine_handles_list_valued_samples(self):
        """Mirrors test_samples_list_from_upstream_uses_first_entry, but for
        the SubjectAnalysis combine path: one dependency returns a list from
        `collect_assets()["samples"]` (e.g. a real bilby_pipe production),
        which must be flattened to a single path per analysis, not passed
        through as a nested list."""
        parts = self._parts(make_subject_analysis(analyses=[
            make_dependency("Bilby1", samples=["/path/to/Bilby1_0.h5", "/path/to/Bilby1_1.h5"]),
            make_dependency("Bilby2"),
        ]))
        samples = self._values_after("--samples", 2, parts)
        self.assertEqual(set(samples), {"/path/to/Bilby1_0.h5", "/path/to/Bilby2.h5"})

    def test_full_combine_includes_all_configs(self):
        parts = self._parts(make_subject_analysis())
        configs = self._values_after("--config", 2, parts)
        self.assertTrue(all(c.endswith(".ini") for c in configs))

    def test_full_combine_sets_resolved_dependencies(self):
        production = make_subject_analysis()
        self._parts(production)
        self.assertEqual(production.resolved_dependencies, ["Bilby1", "Bilby2"])

    def test_full_combine_uses_per_analysis_minimum_and_reference_frequency(self):
        """Guards against a regression back to reading `waveform.minimum
        frequency` (which asimov never populates): use distinct
        `likelihood.minimum frequency` / `waveform.reference frequency`
        values per dependency and check `--f_low`/`--f_ref` carry the
        right value for each label."""
        dep1 = make_dependency(
            "Bilby1", min_freq={"H1": 16, "L1": 20}, reference_frequency=20
        )
        dep2 = make_dependency(
            "Bilby2", min_freq={"H1": 32, "L1": 40}, reference_frequency=50
        )
        parts = self._parts(make_subject_analysis(analyses=[dep1, dep2]))

        labels = self._values_after("--labels", 2, parts)
        f_lows = self._values_after("--f_low", 2, parts)
        f_refs = self._values_after("--f_ref", 2, parts)

        self.assertEqual(dict(zip(labels, f_lows)), {"Bilby1": "16", "Bilby2": "32"})
        self.assertEqual(dict(zip(labels, f_refs)), {"Bilby1": "20", "Bilby2": "50"})

    # --- Incremental refresh (add_to_existing) ---

    def test_incremental_refresh_only_includes_new_label(self):
        self.mock_exists.return_value = True  # home.html already exists
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1"), make_dependency("Bilby2"),
                      make_dependency("Bilby3")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        labels = self._values_after("--labels", 1, parts)
        self.assertEqual(labels, ["Bilby3"])

    def test_incremental_refresh_uses_add_to_existing(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1"), make_dependency("Bilby2"),
                      make_dependency("Bilby3")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        self.assertTrue(self._has("--add_to_existing", parts))
        self.assertTrue(self._has("--existing_webdir", parts))

    def test_incremental_refresh_existing_webdir_matches_webdir(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1"), make_dependency("Bilby2"),
                      make_dependency("Bilby3")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        webdir = parts[parts.index("--webdir") + 1]
        existing = parts[parts.index("--existing_webdir") + 1]
        self.assertEqual(webdir, existing)

    def test_incremental_refresh_sets_full_resolved_dependencies(self):
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1"), make_dependency("Bilby2"),
                      make_dependency("Bilby3")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        self._parts(production)
        self.assertEqual(
            production.resolved_dependencies, ["Bilby1", "Bilby2", "Bilby3"]
        )

    def test_missing_existing_page_falls_back_to_full_rebuild(self):
        # resolved_dependencies is set (it has run before), but the
        # published page is missing on disk -- must not attempt
        # --add_to_existing against a directory that doesn't have one.
        self.mock_exists.return_value = False
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1"), make_dependency("Bilby2"),
                      make_dependency("Bilby3")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        self.assertFalse(self._has("--add_to_existing", parts))
        labels = self._values_after("--labels", 3, parts)
        self.assertEqual(set(labels), {"Bilby1", "Bilby2", "Bilby3"})

    # --- Removal-only refresh (surgical: summarymodify + regenerate) ---

    def test_removal_only_does_not_add_to_existing(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],  # Bilby2 no longer present
        ))
        self.assertFalse(self._has("--add_to_existing", parts))

    def test_removal_only_does_not_recombine_from_scratch(self):
        # No raw per-analysis recombination flags -- this isn't a full
        # rebuild, so none of the single-analysis-derived flags appear.
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        self.assertFalse(self._has("--approximant", parts))
        self.assertFalse(self._has("--config", parts))
        self.assertFalse(self._has("--f_low", parts))

    def test_removal_only_uses_summarymodify_and_summarypages_in_order(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        joined = " ".join(parts)
        self.assertIn("summarymodify", joined)
        self.assertIn("summarypages", joined)
        self.assertLess(joined.index("summarymodify"), joined.index("summarypages"))

    def test_removal_only_removes_correct_label(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        self.assertTrue(self._has("--remove_label", parts))
        self.assertEqual(
            parts[parts.index("--remove_label") + 1], "Bilby2"
        )

    def test_removal_only_overwrites_metafile_in_place(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        self.assertTrue(self._has("--overwrite", parts))

    def test_removal_only_passes_existing_metafile_as_samples(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        # Both the summarymodify and summarypages steps operate on the
        # one existing (metafile) -- not any raw per-analysis result file.
        metafile = os.path.join(
            "/project", "public_html", "GW150914", "CombinedPESummary",
            "pesummary", "samples", "posterior_samples.h5",
        )
        self.assertEqual(parts.count(metafile), 2)

    def test_removal_only_does_not_immediately_shrink_resolved_dependencies(self):
        # Must not be updated until detect_completion() confirms (via the
        # chain's completion marker) that the job actually finished --
        # otherwise the untouched, pre-removal metafile would already
        # satisfy core's "expected labels present" check on its own.
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        self._parts(production)
        self.assertEqual(production.resolved_dependencies, ["Bilby1", "Bilby2"])

    def test_removal_only_records_pending_chain_labels(self):
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        self._parts(production)
        self.assertEqual(
            production.meta["pesummary_pending_chain_labels"], ["Bilby1"]
        )

    def test_removal_only_touches_completion_marker_last(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        ))
        self.assertEqual(parts[-2:], ["touch", "/project/public_html/GW150914/CombinedPESummary/pesummary/.pesummary_chain_complete"])

    def test_removal_only_uses_shell_safe_quoting_for_label_with_space(self):
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby 2"],
        )
        written = self._raw(production)
        # shlex.split must recover the label as one token, not two.
        tokens = shlex.split(written)
        self.assertIn("Bilby 2", tokens)
        self.assertNotIn("Bilby", tokens)

    def test_removal_only_transfers_script_as_relative_argument(self):
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        pipeline = PESummary(production)
        mock_scheduler = MagicMock()
        mock_scheduler.submit.return_value = 42
        pipeline._scheduler = mock_scheduler
        pipeline.submit_dag(dryrun=False)
        job = mock_scheduler.submit.call_args[0][0]
        desc = job.to_htcondor()
        self.assertEqual(desc["arguments"], "pesummary.sh")
        self.assertTrue(desc["transfer_input_files"].endswith("/pesummary.sh"))
        self.assertTrue(os.path.isabs(desc["transfer_input_files"]))

    def test_removal_only_does_not_recollect_assets_for_surviving_analysis(self):
        # Everything needed for the surviving analysis is already in the
        # metafile -- its own pipeline should never be consulted.
        self.mock_exists.return_value = True
        surviving = make_dependency("Bilby1")
        production = make_subject_analysis(
            analyses=[surviving],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        self._parts(production)
        surviving.pipeline.collect_assets.assert_not_called()

    def test_removal_of_multiple_analyses_at_once(self):
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2", "Bilby3"],
        )
        parts = self._parts(production)
        i = parts.index("--remove_label")
        removed = []
        for token in parts[i + 1:]:
            if token.startswith("--"):
                break
            removed.append(token)
        self.assertEqual(set(removed), {"Bilby2", "Bilby3"})
        self.assertEqual(
            production.meta["pesummary_pending_chain_labels"], ["Bilby1"]
        )

    def test_removal_only_live_submit_uses_scheduler(self):
        self.mock_exists.return_value = True
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        pipeline = PESummary(production)
        mock_scheduler = MagicMock()
        mock_scheduler.submit.return_value = 42
        pipeline._scheduler = mock_scheduler
        result = pipeline.submit_dag(dryrun=False)
        mock_scheduler.submit.assert_called_once()
        self.assertEqual(result, 42)
        job = mock_scheduler.submit.call_args[0][0]
        desc = job.to_htcondor()
        self.assertEqual(desc["executable"], "/bin/bash")
        self.assertIn("pesummary.sh", desc["arguments"])

    def test_removal_only_missing_metafile_raises(self):
        # home.html exists (so this is recognised as a removal-only
        # refresh), but the metafile itself is missing.
        self.mock_exists.side_effect = lambda path: path.endswith("home.html")
        production = make_subject_analysis(
            analyses=[make_dependency("Bilby1")],
            resolved_dependencies=["Bilby1", "Bilby2"],
        )
        pipeline = PESummary(production)
        with self.assertRaises(PipelineException):
            pipeline.submit_dag(dryrun=True)

    # --- Mixed add+remove still falls back to a full rebuild ---

    def test_mixed_add_and_remove_falls_back_to_full_rebuild(self):
        self.mock_exists.return_value = True
        parts = self._parts(make_subject_analysis(
            analyses=[make_dependency("Bilby1"), make_dependency("Bilby3")],
            resolved_dependencies=["Bilby1", "Bilby2"],  # Bilby2 gone, Bilby3 new
        ))
        self.assertFalse(self._has("--add_to_existing", parts))
        self.assertFalse(self._has("--remove_label", parts))
        labels = self._values_after("--labels", 2, parts)
        self.assertEqual(set(labels), {"Bilby1", "Bilby3"})


# ---------------------------------------------------------------------------
# TestPESummaryRenameAnalysis
# ---------------------------------------------------------------------------

class TestPESummaryRenameAnalysis(unittest.TestCase):

    def setUp(self):
        self.mock_config = patch("asimov_pesummary.pesummary.config").start()
        self.mock_config.get.side_effect = _config_get

        self.mock_utils = patch("asimov_pesummary.pesummary.utils").start()

        self.mock_exists = patch("asimov_pesummary.pesummary.os.path.exists").start()
        self.mock_exists.return_value = True

        self._open = mock_open()
        patch("builtins.open", self._open).start()

        self.addCleanup(patch.stopall)

    def _run(self, production, old="Bilby1", new="Bilby1_renamed"):
        pipeline = PESummary(production)
        result = pipeline.rename_analysis(old, new, dryrun=True)
        handle = self._open.return_value.__enter__.return_value
        parts = handle.write.call_args[0][0].split()
        return parts, result

    def test_raises_for_non_subject_analysis(self):
        production = make_production()
        pipeline = PESummary(production)
        with self.assertRaises(PipelineException):
            pipeline.rename_analysis("Prod0", "Prod0_renamed", dryrun=True)

    def test_raises_if_metafile_missing(self):
        self.mock_exists.return_value = False
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        pipeline = PESummary(production)
        with self.assertRaises(PipelineException):
            pipeline.rename_analysis("Bilby1", "Bilby1_renamed", dryrun=True)

    def test_uses_summarymodify_labels_syntax(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        parts, _ = self._run(production)
        self.assertIn("Bilby1:Bilby1_renamed", parts)

    def test_overwrites_metafile_in_place(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        parts, _ = self._run(production)
        self.assertIn("--overwrite", parts)

    def test_uses_summarymodify_then_summarypages(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        parts, _ = self._run(production)
        joined = " ".join(parts)
        self.assertIn("summarymodify", joined)
        self.assertIn("summarypages", joined)
        self.assertLess(joined.index("summarymodify"), joined.index("summarypages"))

    def test_does_not_immediately_update_resolved_dependencies(self):
        # As with removal: deferred until detect_completion() confirms the
        # chain's completion marker, not applied at submission time.
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        self._run(production)
        self.assertEqual(
            sorted(production.resolved_dependencies), ["Bilby1", "Bilby2"]
        )

    def test_records_pending_chain_labels(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        self._run(production)
        self.assertEqual(
            sorted(production.meta["pesummary_pending_chain_labels"]),
            ["Bilby1_renamed", "Bilby2"],
        )

    def test_resolved_dependencies_none_stays_none(self):
        production = make_subject_analysis(resolved_dependencies=None)
        self._run(production)
        self.assertIsNone(production.resolved_dependencies)
        self.assertNotIn("pesummary_pending_chain_labels", production.meta)

    def test_dryrun_returns_zero(self):
        production = make_subject_analysis(resolved_dependencies=["Bilby1", "Bilby2"])
        _, result = self._run(production)
        self.assertEqual(result, 0)


if __name__ == "__main__":
    unittest.main()
