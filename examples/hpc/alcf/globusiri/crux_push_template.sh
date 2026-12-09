#!/bin/bash -l
# GlobusIRI job script template for harvester PUSH mode on ALCF Crux.
#
# Used through crux_push_job.yaml (template_file). Crux's IRI runs this script once, on the first
# node. That copy extracts the input archive (if any), then starts the ranks with Cray PALS
# mpiexec (n_node x n_process_per_node ranks, n_core_per_node / n_process_per_node cores each),
# each running this same script with --globusiri-rank; each rank ($PALS_RANKID) runs its share of the worker's PanDA jobs, one push-mode pilot per job.
# Resources, stdout and stderr come from the IRI job spec, not from #PBS lines.
#
# Rendered by GlobusIRI with Python str.format_map: {{name}} placeholders are replaced and
# unknown ones are left as they are. So write shell variables as $VAR, never with braces and
# ':' (as in ${{VAR:-x}}), and do not use shell functions, arrays or empty braces.
set -o pipefail
export TZ=UTC0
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

# ---- the first copy: start the ranks ----
if [ "$1" != "--globusiri-rank" ]; then
    echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] start of IRI job on $(hostname), PBS job $PBS_JOBID"
    # ---- output stage-out: on exit, this copy packs the output files into globusiri_outputs.tar.gz ----
    # On only when the job file (or harvester) sets archive_outputs: true: GlobusIRI renders
    # {{archiveOutputs}} as true/false and {{outputFiles}} as staging.https_stageout.files (relative
    # to the run dir, space separated). GlobusIRI downloads the archive and extracts the files
    # locally, as it would download them on their own. Because this template mentions
    # globusiri_outputs.tar.gz, GlobusIRI does not insert its own stage-out block.
    # Only this first copy packs, when it exits (after mpiexec, so all ranks are done); the
    # EXIT trap keeps the script's exit code.
    GLOBUSIRI_OUT_FILES="{outputFiles}"
    if [ "{archiveOutputs}" = "true" ] && [ -n "$GLOBUSIRI_OUT_FILES" ]; then
        trap 'GLOBUSIRI_OUT_RC=$?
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
    if ! command -v mpiexec >/dev/null 2>&1; then
        . /etc/profile
        [ -f /opt/cray/pe/lmod/lmod/init/profile ] && . /opt/cray/pe/lmod/lmod/init/profile
        module load cray-pals
    fi
    echo "mpiexec -n $GLOBUSIRI_NPROC --ppn $GLOBUSIRI_NPROC_PER_NODE --depth $GLOBUSIRI_NCORE_PER_PROC --cpu-bind depth $0 --globusiri-rank"
    mpiexec -n "$GLOBUSIRI_NPROC" --ppn "$GLOBUSIRI_NPROC_PER_NODE" --depth "$GLOBUSIRI_NCORE_PER_PROC" --cpu-bind depth \
        /bin/bash "$0" --globusiri-rank
    GLOBUSIRI_RC=$?
    echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] end of IRI job, mpiexec exited with $GLOBUSIRI_RC"
    exit $GLOBUSIRI_RC
fi

# ---- site setup (Crux), in each rank ----
. /etc/profile
[ -f /opt/cray/pe/lmod/lmod/init/profile ] && . /opt/cray/pe/lmod/lmod/init/profile
module load cray-python
export HARVESTER_DIR=/lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/harvester-crux
export ATLAS_LOCAL_ROOT_BASE=/lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/alrb/ATLASLocalRootBase
export cvmfsexecExtra=/lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/image/cvmfsexec_4.51_el9
export localScratchBase=/lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/IRI_workdir/cvmfsexec_cache/
export HARVESTER_MAPTYPE={mapType}
export Local_Pilot={pilotPy}
export PILOT_PY={pilotPy}
export PILOT_USER={pilotUser}
export PILOT_JOB_LABEL={prodSourceLabel}
export PILOT_EXTRA_ARGS="{pilotExtraArgs}"
# pilot wrapper (alcf_wrapper-wrapper-3.sh: CVMFSExec + container), copied into each job's
# directory; in PUSH mode it runs the pilot in harvester PUSH mode in that directory.
# The copy from the input archive (inputs.pilotWrapper), else the one on Crux.
if [ -n "{pilotWrapper}" ] && [ -f "{work_dir}/{pilotWrapper}" ]; then
    export PILOT_WRAPPER="{work_dir}/{pilotWrapper}"
else
    export PILOT_WRAPPER="{pilotWrapperPath}"
fi
echo "[globusiri] rank $PALS_RANKID: pilot wrapper $PILOT_WRAPPER"
export HARVESTER_SUBMIT_MODE=PUSH
# HPC Rucio base path (queue config e2e_base_path): after the pilot, the wrapper links each output
# file (output.list) to its Rucio path there, where GlobusIriStager reads it. "" disables.
export GLOBUSIRI_E2E_BASE_PATH="{e2eBasePath}"
# an old wrapper without PUSH mode would start a PULL pilot in <job dir>/$PBS_JOBID/<rank>
if ! grep -q HARVESTER_SUBMIT_MODE "$PILOT_WRAPPER" 2>/dev/null; then
    echo "[globusiri] rank $PALS_RANKID: pilot wrapper $PILOT_WRAPPER does not support HARVESTER_SUBMIT_MODE=PUSH" >&2
    exit 1
fi

# ---- rank of this process ----
GLOBUSIRI_RANK="$SLURM_PROCID"
[ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="$PALS_RANKID"
[ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK="$PMI_RANK"
[ -n "$GLOBUSIRI_RANK" ] || GLOBUSIRI_RANK=0
GLOBUSIRI_NRANKS="$SLURM_NTASKS"
[ -n "$GLOBUSIRI_NRANKS" ] || GLOBUSIRI_NRANKS="$GLOBUSIRI_NPROC"

# ---- push mode: the jobs of this worker, given out to the ranks ----
# {jobsFile} lists the PandaIDs; rank r runs lines r, r + N, r + 2N, ... (N ranks) one after
# the other. Each job's files are in <run dir>/<PandaID>/ (from the input archive):
#   HPCJobs.json, PoolFileCatalog_H.xml  written by harvester's messenger
#   globusiri_input_links.txt            "LFN PATH" of the inputs staged in by the preparator
# The pilot runs in harvester PUSH mode in that directory. It writes worker_attributes.json,
# jobReport.json, event_status.dump.json and workernode_map.json there (the job's final report);
# this rank packs them into
# outputs/<PandaID>_report.tar.gz, which GlobusIRI downloads and harvester's monitor extracts
# into the job's access point. The outputs themselves stay on the HPC for harvester's stager:
# the wrapper links them to their Rucio paths under $GLOBUSIRI_E2E_BASE_PATH.
GLOBUSIRI_JOBS_FILE="{work_dir}/{jobsFile}"
GLOBUSIRI_OUTPUTS="{work_dir}/outputs"
mkdir -p "$GLOBUSIRI_OUTPUTS"
if [ ! -f "$GLOBUSIRI_JOBS_FILE" ]; then
    echo "[globusiri] rank $GLOBUSIRI_RANK: no jobs file $GLOBUSIRI_JOBS_FILE" >&2
    exit 1
fi
GLOBUSIRI_RC=0
GLOBUSIRI_INDEX=0
while read -r PANDAID; do
    [ -n "$PANDAID" ] || continue
    if [ $((GLOBUSIRI_INDEX % GLOBUSIRI_NRANKS)) -eq "$GLOBUSIRI_RANK" ]; then
        export HARVESTER_WORKDIR="{work_dir}/$PANDAID"
        export HARVESTER_ACCESS_POINT="$HARVESTER_WORKDIR"
        cd "$HARVESTER_WORKDIR" || exit 1
        # link the staged-in input files into the job directory (the PFC names them by LFN)
        if [ -f globusiri_input_links.txt ]; then
            while read -r LFN PFN; do
                [ -n "$LFN" ] && ln -sfn "$PFN" "$LFN"
            done < globusiri_input_links.txt
        fi
        echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] rank $GLOBUSIRI_RANK/$GLOBUSIRI_NRANKS: PanDA job $PANDAID in $HARVESTER_WORKDIR"
        # ---- the pilot, in harvester PUSH mode, through the site pilot wrapper ----
        # The wrapper runs pilot.py from $HARVESTER_WORKDIR with
        #   --harvester-submit-mode PUSH --harvester-workdir $HARVESTER_WORKDIR
        cp "$PILOT_WRAPPER" "$HARVESTER_WORKDIR/wrapper-wrapper-3.sh"
        /bin/bash ./wrapper-wrapper-3.sh "$PANDA_QUEUE" "$HARVESTER_WORKDIR" \
            < /dev/null 2>&1 | sed -e "s/^/pilot_$GLOBUSIRI_RANK-$PANDAID: /"
        JOB_RC=$?
        echo "$JOB_RC" > globusiri_pilot_exit_code
        echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] rank $GLOBUSIRI_RANK: PanDA job $PANDAID, pilot exited with $JOB_RC"
        [ "$JOB_RC" -eq 0 ] || GLOBUSIRI_RC=$JOB_RC
        # pack the pilot's files for harvester (written to a temporary name, then renamed)
        REPORT_FILES="globusiri_pilot_exit_code"
        for f in worker_attributes.json jobReport.json event_status.dump.json workernode_map.json; do
            [ -f "$f" ] && REPORT_FILES="$REPORT_FILES $f"
        done
        tar -czf "$GLOBUSIRI_OUTPUTS/.$PANDAID.tmp" $REPORT_FILES \
            && mv -f "$GLOBUSIRI_OUTPUTS/.$PANDAID.tmp" "$GLOBUSIRI_OUTPUTS/$PANDAID"_report.tar.gz \
            || echo "[globusiri] rank $GLOBUSIRI_RANK: failed to pack the report of $PANDAID" >&2
        cd "{work_dir}" || exit 1
    fi
    GLOBUSIRI_INDEX=$((GLOBUSIRI_INDEX + 1))
done < "$GLOBUSIRI_JOBS_FILE"

echo "[$(date -u '+%m-%d-%y %H:%M:%S %Z')] rank $GLOBUSIRI_RANK: end of IRI job"
exit $GLOBUSIRI_RC
