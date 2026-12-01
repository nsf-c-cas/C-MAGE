"""Transport-independent extraction; job persistence belongs to the caller."""
import json
from .config import JobError
from .files import Root
from .science import checked_models
from .resident import Residents

PYTHONS = {'visualheist': '/opt/visualheist/bin/python',
           'decimer': '/opt/decimer/bin/python', 'cxmolscribe': '/opt/cxmolscribe/bin/python'}


class Pipeline:
    def __init__(self, cfg):
        self.cfg = cfg
        self.residents = Residents(cfg, PYTHONS) if getattr(cfg, 'model_mode', 'per_request') == 'resident' else None

    def stage(self, stage, directory, context, prepare=False):
        context.check()
        context.report(stage)
        if self.residents and not prepare:
            self.residents.workers[stage].execute(directory, context)
            return
        command = [PYTHONS[stage], '-m', 'cmage_mcp.science', stage,
                   '--source', str(self.cfg.source), '--models', str(self.cfg.models)]
        if prepare:
            command.append('--prepare')
        return context.run(command, directory, directory / 'logs' / (stage + '.log'))

    def prepare(self, directory, context):
        checked_models(self.cfg.models)
        if self.residents:
            self.residents.prepare(context)
            return
        for stage in PYTHONS:
            self.stage(stage, directory, context, prepare=True)

    def extract(self, record, directory, context):
        context.report('validating')
        with_root = Root(directory)
        try:
            if with_root.digest(record['input_file']) != record['sha256']:
                raise JobError('INPUT_CHANGED')
            model_manifest = checked_models(self.cfg.models)
            with_root.atomic('work/input.json', dict(input_file=record['input_file'],
                sha256=record['sha256'], input_kind=record['input_kind'],
                model_mode=getattr(self.cfg, 'model_mode', 'per_request'),
                model_manifest=model_manifest, source_commit=model_manifest['source_commit'],
                software_manifest=(json.loads((self.cfg.source / 'runtime.json').read_text())
                                   if (self.cfg.source / 'runtime.json').is_file() else None)))
            if record['input_kind'] == 'pdf':
                self.stage('visualheist', directory, context)
                figures = with_root.json('work/figures.json')
            elif record['input_kind'] == 'figure':
                figures = [dict(figure_id='f000001', path=record['input_file'], page=None, bounding_box=None)]
                with_root.atomic('work/figures.json', figures)
            else:
                figures = []
            if record['input_kind'] == 'molecule':
                segments = [dict(figure_id=None, segment_id='s000001', path=record['input_file'],
                                 page=None, bounding_box=None)]
                with_root.atomic('work/segments.json', segments)
            elif figures:
                self.stage('decimer', directory, context)
                segments = with_root.json('work/segments.json', self.cfg.job_budget)
            else:
                segments = []
            if segments:
                self.stage('cxmolscribe', directory, context)
            else:
                with_root.atomic('work/predictions.json', [])
            context.check()
            context.report('packaging')
            context.run([PYTHONS['cxmolscribe'], '-m', 'cmage_mcp.package'], directory,
                        directory / 'logs/packaging.log')
            context.check()
        finally:
            with_root.close()
