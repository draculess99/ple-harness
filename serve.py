# Copyright 2026 The ple-baseline authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Entrypoint that serves `harness.solve` over the serve protocol on `$PORT`.

The agent lives in `harness.py` (the competition requires a `harness.py`); this file only starts it, following the
pattern of the official `pi-opus` sample.
"""

import harness
import taskbridge

if __name__ == "__main__":
  taskbridge.run(harness.solve)
