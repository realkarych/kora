FROM python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149
COPY deps/ /usr/local/lib/python3.11/site-packages/
COPY kora/ /usr/local/lib/python3.11/site-packages/kora/
COPY scripted_model.py /usr/local/lib/python3.11/site-packages/tests/plugins/harness/claude/scripted_model.py
COPY --chmod=0555 claude codex pi /opt/kora/
COPY candidate.py /opt/kora/candidate.py
RUN install -d -m 0700 -o 65534 -g 65534 /work
