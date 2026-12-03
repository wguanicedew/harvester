#!/bin/bash
# GlobusIRI job script template for harvester PULL mode on NERSC Perlmutter.
#
# Used through perlmutter_pull_job.yaml (template_file). NERSC's IRI runs this script under srun,
# once per rank (n_node x n_process_per_node copies), so do not call srun here: each copy is
# one rank ($SLURM_PROCID) and runs one pull-mode pilot that gets its job from PanDA. Rank 0 extracts the input archive (if any)
# while the other ranks wait. Resources, stdout and stderr come from the IRI job spec, not
# from #SBATCH lines.
#
# Rendered by GlobusIRI with Python str.format_map: {{name}} placeholders are replaced and
# unknown ones are left as they are. So write shell variables as $VAR, never with braces and
# ':' (as in ${{VAR:-x}}), and do not use shell functions, arrays or empty braces.
set -o pipefail
export TZ=UTC0
echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] start of IRI job on $(hostname), rank $SLURM_PROCID of $SLURM_NTASKS, slurm job $SLURM_JOB_ID"
cd "{work_dir}" || exit 1

# ---- input stage-in: rank 0 extracts the input archive, the other ranks wait ----
# The script may run once, or once per rank (NERSC's IRI starts it under srun per rank);
# the rank comes from the launcher's environment and is 0 if none is set. Other ranks give
# up after $GLOBUSIRI_STAGEIN_TIMEOUT seconds (default 1800).
GLOBUSIRI_ARCHIVE="{inputArchive}"
if [ -n "$GLOBUSIRI_ARCHIVE" ]; then
    cd "{work_dir}" || exit 1
    GLOBUSIRI_RANK="${SLURM_PROCID-}"
    [ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="${PMIX_RANK-}"
    [ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="${PMI_RANK-}"
    [ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="${PALS_RANKID-}"
    [ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="${OMPI_COMM_WORLD_RANK-}"
    [ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK=0
    if [ "$GLOBUSIRI_RANK" = "0" ]; then
        if [ ! -f .globusiri_inputs.done ]; then
            rm -f .globusiri_inputs.failed
            echo "[globusiri] rank 0: extracting $GLOBUSIRI_ARCHIVE"
            if tar -xzf "$GLOBUSIRI_ARCHIVE"; then
                touch .globusiri_inputs.done
            else
                touch .globusiri_inputs.failed
                echo "[globusiri] rank 0: failed to extract $GLOBUSIRI_ARCHIVE" >&2
                exit 1
            fi
        fi
    else
        GLOBUSIRI_WAITED=0
        while [ ! -f .globusiri_inputs.done ]; do
            if [ -f .globusiri_inputs.failed ]; then
                echo "[globusiri] rank $GLOBUSIRI_RANK: rank 0 failed to extract $GLOBUSIRI_ARCHIVE" >&2
                exit 1
            fi
            if [ "$GLOBUSIRI_WAITED" -ge "${GLOBUSIRI_STAGEIN_TIMEOUT-1800}" ]; then
                echo "[globusiri] rank $GLOBUSIRI_RANK: timed out waiting for $GLOBUSIRI_ARCHIVE" >&2
                exit 1
            fi
            sleep 2
            GLOBUSIRI_WAITED=$((GLOBUSIRI_WAITED + 2))
        done
    fi
fi
# ---- end input stage-in ----

# ---- output stage-out: on exit, rank 0 packs the output files into globusiri_outputs.tar.gz ----
# On only when the job file (or harvester) sets archive_outputs: true: GlobusIRI renders
# {{archiveOutputs}} as true/false and {{outputFiles}} as staging.https_stageout.files (relative
# to the run dir, space separated). GlobusIRI downloads the archive and extracts the files
# locally, as it would download them on their own. Because this template mentions
# globusiri_outputs.tar.gz, GlobusIRI does not insert its own stage-out block.
# Each rank marks .globusiri_ranks/<rank>.started now and <rank>.done on exit; rank 0 waits
# until ranks 1 .. N-1 are done (N = $SLURM_NTASKS, else nNode x nProcessPerNode; at most
# $GLOBUSIRI_STAGEOUT_TIMEOUT seconds, default 1800), then packs the files that exist. The EXIT trap keeps the script's exit code.
GLOBUSIRI_OUT_FILES="{outputFiles}"
if [ "{archiveOutputs}" = "true" ] && [ -n "$GLOBUSIRI_OUT_FILES" ]; then
    GLOBUSIRI_OUT_RANK="${SLURM_PROCID-}"
    [ -n "$GLOBUSIRI_OUT_RANK" ] || GLOBUSIRI_OUT_RANK="${PMIX_RANK-}"
    [ -n "$GLOBUSIRI_OUT_RANK" ] || GLOBUSIRI_OUT_RANK="${PMI_RANK-}"
    [ -n "$GLOBUSIRI_OUT_RANK" ] || GLOBUSIRI_OUT_RANK="${PALS_RANKID-}"
    [ -n "$GLOBUSIRI_OUT_RANK" ] || GLOBUSIRI_OUT_RANK="${OMPI_COMM_WORLD_RANK-}"
    [ -n "$GLOBUSIRI_OUT_RANK" ] || GLOBUSIRI_OUT_RANK=0
    GLOBUSIRI_OUT_NRANKS="${SLURM_NTASKS-}"
    [ -n "$GLOBUSIRI_OUT_NRANKS" ] || GLOBUSIRI_OUT_NRANKS=$(({nNode} * {nProcessPerNode}))
    mkdir -p "{work_dir}/.globusiri_ranks"
    touch "{work_dir}/.globusiri_ranks/$GLOBUSIRI_OUT_RANK.started"
    trap 'GLOBUSIRI_OUT_RC=$?
if [ "$GLOBUSIRI_OUT_RANK" != "0" ]; then
    touch "{work_dir}/.globusiri_ranks/$GLOBUSIRI_OUT_RANK.done"
    exit $GLOBUSIRI_OUT_RC
fi
GLOBUSIRI_OUT_WAITED=0
while :; do
    GLOBUSIRI_OUT_PENDING=0
    GLOBUSIRI_OUT_R=1
    while [ "$GLOBUSIRI_OUT_R" -lt "$GLOBUSIRI_OUT_NRANKS" ]; do
        [ -e "{work_dir}/.globusiri_ranks/$GLOBUSIRI_OUT_R.done" ] || GLOBUSIRI_OUT_PENDING=$((GLOBUSIRI_OUT_PENDING + 1))
        GLOBUSIRI_OUT_R=$((GLOBUSIRI_OUT_R + 1))
    done
    [ "$GLOBUSIRI_OUT_PENDING" -gt 0 ] || break
    if [ "$GLOBUSIRI_OUT_WAITED" -ge "${GLOBUSIRI_STAGEOUT_TIMEOUT-1800}" ]; then
        echo "[globusiri] rank 0: $GLOBUSIRI_OUT_PENDING rank(s) still running after $GLOBUSIRI_OUT_WAITED s; packing outputs anyway" >&2
        break
    fi
    sleep 2
    GLOBUSIRI_OUT_WAITED=$((GLOBUSIRI_OUT_WAITED + 2))
done
cd "{work_dir}" || exit $GLOBUSIRI_OUT_RC
set --
for GLOBUSIRI_OUT_F in $GLOBUSIRI_OUT_FILES; do
    if [ -f "$GLOBUSIRI_OUT_F" ]; then
        set -- "$@" "$GLOBUSIRI_OUT_F"
    else
        echo "[globusiri] output file $GLOBUSIRI_OUT_F not found; not packed" >&2
    fi
done
echo "[globusiri] packing $# output file(s) into globusiri_outputs.tar.gz"
if [ "$#" -gt 0 ]; then
    tar -czf globusiri_outputs.tar.gz.tmp -- "$@"
else
    tar -czf globusiri_outputs.tar.gz.tmp -T /dev/null
fi && mv -f globusiri_outputs.tar.gz.tmp globusiri_outputs.tar.gz \
    || echo "[globusiri] failed to pack globusiri_outputs.tar.gz" >&2
exit $GLOBUSIRI_OUT_RC' EXIT
fi
# ---- end output stage-out ----

# ---- harvester and PanDA environment ----
export PANDA_QUEUE={pandaQueueName}
export PANDA_JSID=harvester-{harvesterID}
export HARVESTER_ID={harvesterID}
export HARVESTER_WORKER_ID={workerID}
export GTAG={gtag}
export APFMON=http://apfmon.lancs.ac.uk/api
export APFFID={harvesterID}
export GLOBUSIRI_RUN_ID={runID}
export GLOBUSIRI_NNODE={nNode}
export GLOBUSIRI_NPROC_PER_NODE={nProcessPerNode}
export GLOBUSIRI_NPROC=$(({nNode} * {nProcessPerNode}))
export GLOBUSIRI_NCORE_PER_PROC={nCorePerProcess}

# uploaded next to this script (or extracted from the input archive); "" if not uploaded
if [ -n "{pandaTokenFilename}" ] && [ -f "{work_dir}/{pandaTokenFilename}" ] && [ -n "{pandaTokenKeyPath}" ] && [ -f "{work_dir}/{pandaTokenKeyPath}" ]; then
    export PANDA_AUTH_ORIGIN={tokenOrigin}
    export PANDA_AUTH_TOKEN={work_dir}/{pandaTokenFilename}
    export PANDA_AUTH_TOKEN_KEY={work_dir}/{pandaTokenKeyPath}
    echo "Using PANDA_AUTH_TOKEN: $PANDA_AUTH_TOKEN"
else
    echo "PANDA_AUTH_TOKEN not found or not accessible"
fi
if [ -n "{x509UserProxy}" ] && [ -f "{work_dir}/{x509UserProxy}" ]; then
    export X509_USER_PROXY={work_dir}/{x509UserProxy}
    echo "Using X509_USER_PROXY: $X509_USER_PROXY"
else
    echo "X509_USER_PROXY not found or not accessible"
fi

# cores per pilot (one pilot per rank)
export ATHENA_PROC_NUMBER_JOB={nCorePerProcess}
export ATHENA_PROC_NUMBER={nCorePerProcess}
export ATHENA_CORE_NUMBER={nCorePerProcess}

# ---- site setup (Perlmutter) ----
module load python/3.13-26.8.0
export HARVESTER_DIR=/global/common/software/m2616/harvester-perlmutter/venv/py_3_13_11
export HARVESTER_MAPTYPE=NoJob
# pilot wrapper, copied into each rank's directory
export PILOT_WRAPPER={pilotWrapper}

# ---- rank of this process ----
GLOBUSIRI_RANK="$SLURM_PROCID"
[ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="$PALS_RANKID"
[ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="$PMI_RANK"
[ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK=0
GLOBUSIRI_NRANKS="$SLURM_NTASKS"
[ -n "$GLOBUSIRI_NRANKS" ] || GLOBUSIRI_NRANKS="$GLOBUSIRI_NPROC"

# ---- one pull-mode pilot per rank, in its own directory ----
GLOBUSIRI_RANK_DIR={work_dir}/rank_$GLOBUSIRI_RANK
mkdir -p "$GLOBUSIRI_RANK_DIR"
cp "$PILOT_WRAPPER" "$GLOBUSIRI_RANK_DIR/wrapper-wrapper-3.sh"
cd "$GLOBUSIRI_RANK_DIR" || exit 1
export HARVESTER_ACCESS_POINT="$GLOBUSIRI_RANK_DIR"
echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] rank $GLOBUSIRI_RANK/$GLOBUSIRI_NRANKS: pull-mode pilot in $GLOBUSIRI_RANK_DIR"
/bin/bash ./wrapper-wrapper-3.sh "$PANDA_QUEUE" "$HARVESTER_ACCESS_POINT" < /dev/null 2>&1 | sed -e "s/^/pilot_$GLOBUSIRI_RANK: /"
GLOBUSIRI_RC=$?
echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] rank $GLOBUSIRI_RANK: pilot exited with $GLOBUSIRI_RC"

echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] rank $GLOBUSIRI_RANK: end of IRI job"
exit $GLOBUSIRI_RC
