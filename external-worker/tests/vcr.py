import os
from pathlib import Path

import vcr
from vcr import VCR

# Replay only by default, so the suite cannot quietly reach a real Flowable when
# a request is missing from a cassette: vcrpy raises instead. Set VCR_RECORD to
# record, for example VCR_RECORD=all to re-record every interaction or
# VCR_RECORD=once to record a cassette that does not exist yet.
# https://vcrpy.readthedocs.io/en/latest/usage.html
RECORD_MODE = os.getenv('VCR_RECORD', 'none')

my_vcr = vcr.VCR(
    cassette_library_dir=str(Path(__file__).parent.absolute()) + '/fixtures/cassettes',
    path_transformer=VCR.ensure_suffix('.yml'),
    record_mode=RECORD_MODE,
    decode_compressed_response=True,
)
