#!/bin/bash
shopt -s expand_aliases
set +x
#DPBmodule load python

function log() {
  dt=$(date --utc +"%Y-%m-%d %H:%M:%S,%3N [wrapper-wrapper]")
  echo "$dt $@"
}

function err() {
  dt=$(date --utc +"%Y-%m-%d %H:%M:%S,%3N [wrapper-wrapper]")
  echo "$dt $@" >&2
}

function trap_handler() {
  if [[ -n "${pilotpid}" ]]; then
    log "WARNING: trap caught signal:$1, signalling pilot PID: $pilotpid"
    err "WARNING: trap caught signal:$1, signalling pilot PID: $pilotpid"
    #DPBkill -s $1 $pilotpid                                                                                                                                                                                                                
    #DPBwait                                                                                                                                                                                                                                
  else
    log "WARNING: trap Caught signal:$1 prio to getting pilot PID:"
  fi
}

trap 'trap_handler 2' SIGINT
trap 'trap_handler 3' SIGQUIT
trap 'trap_handler 7' SIGBUS
trap 'trap_handler 10' SIGUSR1
trap 'trap_handler 11' SIGSEGV
trap 'trap_handler 12' SIGUSR2
trap 'trap_handler 15' SIGTERM
trap 'trap_handler 18' SIGCONT
trap 'trap_handler 24' SIGXCPU

export TZ=UTC0

echo "[$(date -u "+%m-%d-%y %H:%M:%S %Z")] trap_handler done"

echo "[$(date -u "+%m-%d-%y %H:%M:%S %Z")] Start CVMFSExec functions"

#====== CVMFSExec functions ===========================================
clean_cvmfsexec() {
    echo "[$SECONDS] Cleaning up stale FUSE mounts from previous jobs"
    for repo in $CVMFS_REPOS; do
        /usr/bin/fusermount -u "${JOBTMP}/cvmfsexec/dist/cvmfs/${repo}" >& /dev/null
    done
    echo "[$SECONDS] Cleaning up stale files"
    rm -rf "$JOBTMP"
}

check_cvmfsexec() {
    ready=0
    for repo in $CVMFS_REPOS; do
        if ! df -h | grep -q "$repo"; then
            ready=1
            break
        fi
    done
    return $ready
}

setup_cvmfsexec() {
    # Setup CVMFSExec
    echo "[$SECONDS] Installing CVMFSExec $cvmfsexec_home"
    cat "$cvmfsexec_home/latestVersion"
    cat "$cvmfsexec_home/cvmfsexecVersion.sh"
    "$cvmfsexec_home/install" -z -s -p "$JOBTMP" -c "$cvmfsexec_home/default.local"
    echo "[$SECONDS] Mounting CVMFS"
    sh "$JOBTMP/cvmfsexec/mount.sh"
    echo "[$SECONDS] Mounting CVMFS"
    "$JOBTMP/cvmfsexec" $CVMFS_REPOS -- /bin/bash
}

setup_cvmfsexec_exe() {
    # Setup CVMFSExec
    echo "[$SECONDS] Making tmpdir for CVMFSExec"
    mkdir -p "$2"
    echo "[$SECONDS] cp over self extract cvmfsExec $1 to $2"
    cp -v "$1" "$2/$(basename "$1")"
    chmod +x "$2/$(basename "$1")"
}

wait_for_cvmfsexec() {
    max_iterations=5
    i=0
    while true; do
        i=$((i+1))
        if [ $i -eq $max_iterations ]; then
            echo "[$SECONDS] Exhausted waiting for CVMFSExec.. giving up"
            break
        fi
        if check_cvmfsexec; then
            echo "[$SECONDS] CVMFSExec is ready! Continuing"
            break
        else
            echo "[$SECONDS] Not yet ready. Sleeping 120s"
            sleep 120
        fi
    done
}

#######################################################################
# main                                                                #
#######################################################################
echo "[$(date -u "+%m-%d-%y %H:%M:%S %Z")] Start main"
PANDA_QUEUE=$1
HARVESTER_ACCESS_POINT=$2
# Optional, from the environment (set by the GlobusIRI Crux job templates):
#   HARVESTER_SUBMIT_MODE  PULL (default): the pilot gets its job from PanDA, in a new
#                          directory $HARVESTER_ACCESS_POINT/$PBS_JOBID/<rank>.
#                          PUSH: harvester gave the job; the pilot runs in harvester PUSH mode
#                          in $HARVESTER_ACCESS_POINT (the job directory with HPCJobs.json).
#   PILOT_JOB_LABEL        pilot -j (prodSourceLabel), default managed
#   PILOT_USER             pilot --pilot-user, default ATLAS
#   PILOT_EXTRA_ARGS       more pilot.py arguments
HARVESTER_SUBMIT_MODE=$(echo "${HARVESTER_SUBMIT_MODE:-PULL}" | tr '[:lower:]' '[:upper:]')
echo "[$(date -u "+%m-%d-%y %H:%M:%S %Z")] harvester submit mode: $HARVESTER_SUBMIT_MODE"

# rank of this process under mpiexec (PBS_TASKNUM is the same for all ranks started by
# Cray PALS mpiexec), so that ranks on the same node do not share a CVMFSExec directory
WRAPPER_RANK="${PALS_RANKID:-${PMI_RANK:-${SLURM_PROCID:-${PBS_TASKNUM:-0}}}}"

# setup cvmfsexec
CVMFS_REPOS="config-osg.opensciencegrid.org atlas.cern.ch atlas-condb.cern.ch atlas-nightlies.cern.ch sft.cern.ch sft-nightlies.cern.ch unpacked.cern.ch"
run_container=false
echo "[$(date -u "+%m-%d-%y %H:%M:%S %Z")] Setting up CVMFSExec"

if ! check_cvmfsexec; then
  run_container=true
  echo "[$SECONDS] CVMFS is not available. Will set it up using CVMFSExec"
  echo "[$SECONDS] Setting up CVMFSExec"

  echo "[$SECONDS] 1. Trying to use CVMFSExec executable from $cvmfsexecExtra...."
  if [[ ! -e "$cvmfsexecExtra" ]]; then
    echo "[$SECONDS] WARNING: cvmfsexecExtra $cvmfsexecExtra does not exist."
    echo "[$SECONDS] 2. Assuming CVMFS will be mounted inside of container via CVMFSExec."
  else
    echo "[$SECONDS] found CVMFSExec executable $cvmfsexecExtra. Will use it to setup CVMFS in the container."

    # UNIQUE_ID="${PBS_JOBID}_${PBS_ARRAY_INDEX:-0}_${PBS_TASKNUM:-0}"
    # SAFE_ID=$(echo "$UNIQUE_ID" | tr -cd '[:alnum:]_-')
    JOBTMP="$localScratchBase/$PBS_JOBID/$WRAPPER_RANK"
    echo "[$SECONDS] CVMFSExec executable will be extracted to $JOBTMP"
    setup_cvmfsexec_exe "$cvmfsexecExtra" "$JOBTMP"

    echo "[$SECONDS] Set CVMFS_BASE=$JOBTMP/.cvmfsexec"
    export CVMFS_BASE="$JOBTMP/.cvmfsexec/dist/cvmfs"
  fi
fi

# create unique Harvester workdirectory for each pilot; in PUSH mode it is the job directory
if [ "$HARVESTER_SUBMIT_MODE" = "PUSH" ]; then
  HARVESTER_WORKDIR="$HARVESTER_ACCESS_POINT"
else
  HARVESTER_WORKDIR="$HARVESTER_ACCESS_POINT/${PBS_JOBID}/$WRAPPER_RANK"
fi

echo  [$(date -u "+%m-%d-%y %H:%M:%S %Z")] "create new working directory (if needed) - "$HARVESTER_WORKDIR
if [ ! -e $HARVESTER_WORKDIR ] ; then mkdir -pv $HARVESTER_WORKDIR ; fi
cd $HARVESTER_WORKDIR
echo  [$(date -u "+%m-%d-%y %H:%M:%S %Z")] "Now in working directory - "${PWD}
echo

# create $MACHINEFEATURES/shutdowntime file with the job's expected end time.
# PBS has no direct env var for this (unlike SLURM_JOB_END_TIME), so derive it
# from the requested walltime added to the current time.
export MACHINEFEATURES=$HARVESTER_WORKDIR
PBS_WALLTIME=$(qstat -f "$PBS_JOBID" 2>/dev/null | awk -F'= ' '/Resource_List.walltime/{gsub(/[ \t\r]/,"",$2); print $2}')
if [[ "$PBS_WALLTIME" =~ ^([0-9]+):([0-9]+):([0-9]+)$ ]]; then
  PBS_WALLTIME_SECONDS=$((10#${BASH_REMATCH[1]} * 3600 + 10#${BASH_REMATCH[2]} * 60 + 10#${BASH_REMATCH[3]}))
  PBS_JOB_END_TIME=$(( $(date +%s) + PBS_WALLTIME_SECONDS ))
else
  echo "[$SECONDS] WARNING: could not determine PBS walltime for job $PBS_JOBID"
  PBS_JOB_END_TIME=""
fi
# echo $PBS_JOB_END_TIME > $MACHINEFEATURES/shutdowntime

echo  [$(date -u "+%m-%d-%y %H:%M:%S %Z")] "value of  \$MACHINEFEATURES = " ${MACHINEFEATURES}
echo  [$(date -u "+%m-%d-%y %H:%M:%S %Z")] "ls -l  \$MACHINEFEATURES/shutdowntime = " $(ls -l $MACHINEFEATURES/shutdowntime)
echo  [$(date -u "+%m-%d-%y %H:%M:%S %Z")] "Content of the \$MACHINEFEATURES/shutdowntime file " $(cat $MACHINEFEATURES/shutdowntime)

if [ -z $ATLAS_SW_BASE ]; then
    export ATLAS_SW_BASE=/cvmfs
fi
# Credentials
# export X509_USER_PROXY=$HARVESTER_DIR/globus/lincolnb/harvester-vomsproxy-usatlas

# export ATLAS_LOCAL_ROOT_BASE=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase
if [ -z $ATLAS_LOCAL_ROOT_BASE ]; then
    export ATLAS_LOCAL_ROOT_BASE=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase
fi

# echo [$(date -u "+%m-%d-%y %H:%M:%S %Z")] setup_ALRB
# source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh --quiet
# echo [$(date -u "+%m-%d-%y %H:%M:%S %Z")] finished_setup_ALRB


module use /soft/modulefiles
module load spack-pe-base
module load apptainer

export HTTP_PROXY=http://proxy.alcf.anl.gov:3128
export HTTPS_PROXY=http://proxy.alcf.anl.gov:3128
export http_proxy=http://proxy.alcf.anl.gov:3128
export https_proxy=http://proxy.alcf.anl.gov:3128
# keep pandaserver.cern.ch: the pilot otherwise replaces it with one server behind the alias (e.g. aipanda095.cern.ch)
export PILOT_KEEP_SERVER_ALIAS=1
# proxy.alcf.anl.gov blocks CONNECT to the panda servers (403 ERR_ACCESS_DENIED),
# so route them direct instead of through the proxy.
# export NO_PROXY="pandaserver.cern.ch,aipanda090.cern.ch,${NO_PROXY}"
# export no_proxy="pandaserver.cern.ch,aipanda090.cern.ch,${no_proxy}"

# export FRONTIER_SERVER="(serverurl=http://v4fa.cern.ch/atlr)(serverurl=http://v4fb.cern.ch/atlr)(proxyurl=http://proxy.alcf.anl.gov:3128)"
# export FRONTIER_SERVER="(serverurl=http://atlasfrontier-ai.cern.ch:8000/atlr)(serverurl=http://atlasfrontier1-ai.cern.ch:8000/atlr)(serverurl=http://atlasfrontier2-ai.cern.ch:8000/atlr)(proxyurl=http://fiona8.ucsc.edu:6082)(proxyurl=http://v4f.hl-lhc.net:6082)(proxyurl=http://atlasbpfrontier.cern.ch:3127)(proxyurl=http://atlasbpfrontier.fnal.gov:3127)"
export FRONTIER_SERVER="(serverurl=http://atlasfrontier-ai.cern.ch:8000/atlr)(serverurl=http://atlasfrontier1-ai.cern.ch:8000/atlr)(serverurl=http://atlasfrontier2-ai.cern.ch:8000/atlr)(proxyurl=http://proxy.alcf.anl.gov:3128)"

IMAGE_AREA=/lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/image
# export ATLAS_LOCAL_ROOT_BASE=/lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/alrb/ATLASLocalRootBase/
# source "${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh"
echo "[$SECONDS] Change directory to $HARVESTER_WORKDIR"
cd "$HARVESTER_WORKDIR"

if [ -n "$Local_Pilot" ]; then
  echo "[$SECONDS] Local_Pilot is set, using local pilot at $Local_Pilot"
  pilot_py="$Local_Pilot"
else
  pilot_tar_file="$ATLAS_SW_BASE/atlas.cern.ch/repo/sw/PandaPilot/tar/pilot3.tar.gz"
  echo "[$SECONDS] Local_Pilot is not set, fetching pilot from $pilot_tar_file"
  mkdir -p "$HARVESTER_WORKDIR/pilot"
  tar -xzf "$pilot_tar_file" -C "$HARVESTER_WORKDIR/pilot"
  pilot_py="$HARVESTER_WORKDIR/pilot/pilot3/pilot.py"
fi

if [ -z "$prodsourcelabel" ]; then
  prodsourcelabel=${PILOT_JOB_LABEL:-managed}
fi
pilot_user=${PILOT_USER:-ATLAS}

echo "[$SECONDS] Done with setup, starting pilot wrapper"
# cmd="python3 $pilot_py -q \"$PANDA_QUEUE\" -i PR -j $prodsourcelabel -w generic --url https://pandaserver.cern.ch --pilot-user ATLAS --allow-same-user=False --getjobrequests=150 --notokenrenewal --cleanup True --noworkerpilotstatusupdate -x 50 --debug --cvmfsbase $CVMFS_BASE --cleanup False"
# cmd="export ATLAS_LOCAL_ROOT_BASE=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase; source \${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh --quiet; alias setupATLAS='source \${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh'; lsetup -q \"python pilot-default-SL9\"; lsetup -q rucio xrootd davix psutil; python3 $pilot_py -q \"$PANDA_QUEUE\" -i PR -j $prodsourcelabel -w generic --url https://pandaserver.cern.ch --pilot-user ATLAS --allow-same-user=False --getjobrequests=150 --notokenrenewal --cleanup True --noworkerpilotstatusupdate -x 50 --debug  --cleanup False --noproxyverification"
if [ "$HARVESTER_SUBMIT_MODE" = "PUSH" ]; then
  # one job given by harvester (HPCJobs.json in $HARVESTER_WORKDIR); the pilot writes
  # worker_attributes.json, jobReport.json and event_status.dump.json there for harvester.
  # --cleanup False: the outputs stay on the HPC until harvester's stager moves them.
  # --getjobrequests=1 -x 1: one job per pilot; after it the pilot asks harvester for another
  # job once and ends when none comes (instead of retrying 12 times, 120 s each).
  # -z (--noserverupdate): the pilot does not update PanDA itself; it writes its heartbeats and
  # event_status.dump.json (output paths) for harvester, which stages out and then updates PanDA.
  cmd="source /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/IRI_workdir/venv/bin/activate; cd \"$HARVESTER_WORKDIR\"; python3 $pilot_py -q \"$PANDA_QUEUE\" -j $prodsourcelabel -w generic --url https://pandaserver.cern.ch --port 25443 --pilot-user $pilot_user --allow-same-user=False --getjobrequests=1 -x 1 --notokenrenewal --debug --cleanup False --noproxyverification --noserverupdate --harvester-submit-mode PUSH --harvester-workdir \"$HARVESTER_WORKDIR\" $PILOT_EXTRA_ARGS"
else
  cmd="source /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/IRI_workdir/venv/bin/activate; python3 $pilot_py -q \"$PANDA_QUEUE\" -i PR -j $prodsourcelabel -w generic --url https://pandaserver.cern.ch --port 25443 --pilot-user $pilot_user --allow-same-user=False --getjobrequests=150 --notokenrenewal --cleanup True --noworkerpilotstatusupdate -x 50 --debug  --cleanup False --noproxyverification $PILOT_EXTRA_ARGS"
fi

cat <<EOF4 > "$HARVESTER_WORKDIR/run_cmd.sh"
#!/bin/bash
# runs inside cvmfsexec, so /cvmfs is mounted here
export X509_CERT_DIR=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase/etc/grid-security-emi/certificates
echo "X509_CERT_DIR=\$X509_CERT_DIR"
$cmd
EOF4
chmod +x "$HARVESTER_WORKDIR/run_cmd.sh"

# CVMFS proxy for cvmfs2. cvmfs2 does not read http_proxy; it reads CVMFS_HTTP_PROXY from
# dist/etc/cvmfs/default.local, which in the cvmfsexec build is "auto;DIRECT" (WPAD lookup,
# then direct). Crux compute nodes reach neither the WPAD servers nor the Stratum-1s
# directly, so the mount fails with "Failed to initialize root file catalog (16 - file
# catalog failure)". run.sh sets it to the ALCF proxy (override with CVMFSEXEC_HTTP_PROXY).
CVMFSEXEC_HTTP_PROXY="${CVMFSEXEC_HTTP_PROXY:-http://proxy.alcf.anl.gov:3128}"
# Optional, for debugging the CVMFS mount:
#   CVMFSEXEC_CACHE_BASE  CVMFS cache directory (CVMFS_CACHE_BASE). Default: cvmfsexec's
#                         dist/var/lib/cvmfs under $JOBTMP (on Lustre). A node-local directory
#                         (e.g. /tmp/cvmfs_cache) rules out file locking problems on Lustre;
#                         run.sh adds /<PBS job>/<rank> to it.
#   CVMFSEXEC_DEBUG=1     write the cvmfs2 debug log (CVMFS_DEBUGLOG) next to its syslog.
# run.sh copies the CVMFS logs (.cvmfsexec/log/: <repo>.log, debug.log) to
# $HARVESTER_WORKDIR/cvmfsexec_logs/ before it removes $JOBTMP, and prints their tail when
# the command fails.
CVMFSEXEC_CACHE_BASE="${CVMFSEXEC_CACHE_BASE:-}"
CVMFSEXEC_DEBUG="${CVMFSEXEC_DEBUG:-}"

# run.sh mounts CVMFS via cvmfsexec, runs the pilot inside that mount, then
# stops cvmfsexec and cleans up its installation in $JOBTMP on exit.
# The self-extracting cvmfsexec ($cvmfsexecExtra, made by `makedist -o`) is a stub that
# extracts the tarball after its __TAR_BELOW__ line into .cvmfsexec/ and runs
# .cvmfsexec/cvmfsexec. run.sh does the extraction itself, sets CVMFS_HTTP_PROXY in
# .cvmfsexec/dist/etc/cvmfs/default.local, then runs .cvmfsexec/cvmfsexec.
cat <<EOF3 > "$HARVESTER_WORKDIR/run.sh"
#!/bin/bash
jobtmp="$JOBTMP"
export CVMFS_REPOS="$CVMFS_REPOS"
cvmfs_http_proxy="$CVMFSEXEC_HTTP_PROXY"
cvmfs_cache_base="$CVMFSEXEC_CACHE_BASE"
[ -z "\$cvmfs_cache_base" ] || cvmfs_cache_base="\$cvmfs_cache_base/$PBS_JOBID/$WRAPPER_RANK"
cvmfs_debug="$CVMFSEXEC_DEBUG"
cvmfs_log_dir="$HARVESTER_WORKDIR/cvmfsexec_logs"

mkdir -p "\$jobtmp"
cp "$cvmfsexecExtra" "\$jobtmp/cvmfsexec"
chmod +x "\$jobtmp/cvmfsexec"

stop_cvmfsexec() {
  rc=\$?
  # keep the CVMFS logs: they say why a mount failed
  if [ -d "\$jobtmp/.cvmfsexec/log" ]; then
    mkdir -p "\$cvmfs_log_dir"
    cp -f "\$jobtmp/.cvmfsexec/log/"* "\$cvmfs_log_dir/" 2>/dev/null
    if [ "\$rc" -ne 0 ]; then
      for f in "\$cvmfs_log_dir/"*.log; do
        [ -f "\$f" ] || continue
        echo "[run.sh] last lines of \$f:"
        tail -n 30 "\$f"
      done
    fi
  fi
  echo "[run.sh] Stopping CVMFSExec and cleaning up \$jobtmp"
  for repo in \$CVMFS_REPOS; do
    fusermount -u "\$jobtmp/.cvmfsexec/dist/cvmfs/\$repo" >/dev/null 2>&1
  done
  rm -rf "\$jobtmp"
  if [ -n "\$cvmfs_cache_base" ]; then
    rm -rf "\$cvmfs_cache_base"
    rmdir "\$(dirname "\$cvmfs_cache_base")" 2>/dev/null
  fi
  exit \$rc
}
trap stop_cvmfsexec EXIT

cvmfsexec_cmd="\$jobtmp/cvmfsexec"
tar_start=\$(awk '/^__TAR_BELOW__/ {print NR + 1; exit 0; }' "\$jobtmp/cvmfsexec")
if [ -n "\$tar_start" ]; then
  rm -rf "\$jobtmp/.cvmfsexec"
  mkdir -p "\$jobtmp/.cvmfsexec"
  if tail -n+"\$tar_start" "\$jobtmp/cvmfsexec" | tar -xzmf - -C "\$jobtmp/.cvmfsexec"; then
    cvmfsexec_cmd="\$jobtmp/.cvmfsexec/cvmfsexec"
    default_local="\$jobtmp/.cvmfsexec/dist/etc/cvmfs/default.local"
    touch "\$default_local"
    if [ -n "\$cvmfs_http_proxy" ]; then
      sed -i -e '/^CVMFS_HTTP_PROXY=/d' -e '/^CVMFS_PAC_URLS=/d' "\$default_local"
      echo "CVMFS_HTTP_PROXY=\"\$cvmfs_http_proxy\"" >> "\$default_local"
    fi
    if [ -n "\$cvmfs_cache_base" ]; then
      mkdir -p "\$cvmfs_cache_base"
      sed -i -e '/^CVMFS_CACHE_BASE=/d' "\$default_local"
      echo "CVMFS_CACHE_BASE=\"\$cvmfs_cache_base\"" >> "\$default_local"
    fi
    if [ -n "\$cvmfs_debug" ] && [ "\$cvmfs_debug" != "0" ]; then
      mkdir -p "\$jobtmp/.cvmfsexec/log"
      sed -i -e '/^CVMFS_DEBUGLOG=/d' "\$default_local"
      echo "CVMFS_DEBUGLOG=\"\$jobtmp/.cvmfsexec/log/debug.log\"" >> "\$default_local"
    fi
    echo "[run.sh] \$default_local:"
    cat "\$default_local"
  else
    echo "[run.sh] WARNING: failed to extract \$jobtmp/cvmfsexec; running it as is (CVMFS proxy not set)" >&2
  fi
else
  echo "[run.sh] WARNING: \$jobtmp/cvmfsexec is not self-extracting; running it as is (CVMFS proxy not set)" >&2
fi

"\$cvmfsexec_cmd" \$CVMFS_REPOS -- /bin/bash "$HARVESTER_WORKDIR/run_cmd.sh"
EOF3

chmod +x "$HARVESTER_WORKDIR/run.sh"

echo "Running in el9 container:"
# echo "apptainer exec -B /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas -B /home  /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/image/atlas-grid-almalinux9.sif $HARVESTER_WORKDIR/run.sh"
# apptainer exec -B /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas -B /home /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/software/harvester/image/atlas-grid-almalinux9.sif "$HARVESTER_WORKDIR/run.sh"

# /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/IRI_workdir/containers/x86_64-almalinux9.img
echo "apptainer exec -B /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas -B $JOBTMP:/home  -B $JOBTMP:/srv -B $HARVESTER_ACCESS_POINT /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/IRI_workdir/containers/x86_64-almalinux9.img $HARVESTER_WORKDIR/run.sh"
apptainer exec -B /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas -B $JOBTMP:/home  -B $JOBTMP:/srv -B $HARVESTER_ACCESS_POINT /lus/eagle/projects/ATLAS_workflow_ALCF/usatlas/IRI_workdir/containers/x86_64-almalinux9.img "$HARVESTER_WORKDIR/run.sh"
pilot_rc=$?
echo "[$SECONDS] pilot exited with $pilot_rc"

# ---- PUSH mode: link the outputs to their Rucio paths under the E2E base path ----
# The pilot's mv copytool moved the output and log files into the job directory
# ($HARVESTER_WORKDIR = <run dir>/<PandaID>) and listed them
# in output.list ("LFN URL" lines) and event_status.dump.json (both are read; they should list
# the same files, a difference is reported). Each is hard-linked (copied if that fails) to
# <GLOBUSIRI_E2E_BASE_PATH>/<scope with / for .>/<md5[0:2]>/<md5[2:4]>/<LFN>, md5 of "scope:LFN",
# the scope coming from the job definition (job_definition.json, the pilot's copy of harvester's
# HPCJobs.json: outFiles/scopeOut, logFile/scopeLog). Only this job's directory is handled.
# GlobusIriStager (with e2e_base_path in the queue config) transfers them from there to the
# storage. A file that cannot be linked fails its stage-out there.
if [ "$HARVESTER_SUBMIT_MODE" = "PUSH" ] && [ -n "$GLOBUSIRI_E2E_BASE_PATH" ] && [ "${GLOBUSIRI_E2E_BASE_PATH#\{}" = "$GLOBUSIRI_E2E_BASE_PATH" ]; then
  echo "[$SECONDS] linking the outputs in $HARVESTER_WORKDIR/output.list to $GLOBUSIRI_E2E_BASE_PATH"
  python3 - "$HARVESTER_WORKDIR" "$GLOBUSIRI_E2E_BASE_PATH" <<'EOF_LINK'
import hashlib
import json
import os
import shutil
import sys
from urllib.parse import parse_qs

job_dir, base_path = sys.argv[1], sys.argv[2]

# the job's output and log files: LFN -> path, from output.list ("LFN URL" lines, files in the
# job directory) and event_status.dump.json ({PandaID: [{"path": ..., "type": ...}, ...]}, what
# harvester stages out). Both should list the same files; a difference is reported.
from_list, from_status = {}, {}
out_list = os.path.join(job_dir, "output.list")
if os.path.isfile(out_list):
    with open(out_list) as f:
        for line in f:
            if line.strip():
                lfn = line.split()[0]
                from_list[lfn] = os.path.join(job_dir, lfn)
status_file = os.path.join(job_dir, "event_status.dump.json")
if os.path.isfile(status_file):
    try:
        with open(status_file) as f:
            for entries in json.load(f).values():
                for entry in entries if isinstance(entries, list) else []:
                    path = entry.get("path") if isinstance(entry, dict) else None
                    if path:
                        from_status[os.path.basename(path)] = path
    except (OSError, ValueError, AttributeError) as e:
        print(f"[link_outputs] WARNING: cannot read {status_file}: {e}")
if not from_list and not from_status:
    print(f"[link_outputs] no outputs in {out_list} or {status_file}: nothing to link")
    sys.exit(0)
for lfn in sorted(set(from_list) - set(from_status)):
    print(f"[link_outputs] WARNING: {lfn} is in output.list but not in event_status.dump.json")
for lfn in sorted(set(from_status) - set(from_list)):
    print(f"[link_outputs] WARNING: {lfn} is in event_status.dump.json but not in output.list")
files = dict(from_list)
files.update(from_status)

# LFN -> scope, from the job definition: the pilot moves harvester's HPCJobs.json to
# job_definition.json in its directory ({PandaID: job parameters})
job_def = None
for name in ("job_definition.json", "HPCJobs.json"):
    if os.path.isfile(os.path.join(job_dir, name)):
        job_def = os.path.join(job_dir, name)
        break
if not job_def:
    print(f"[link_outputs] ERROR: no job_definition.json (or HPCJobs.json) in {job_dir}")
    sys.exit(1)
with open(job_def) as f:
    text = f.read()
try:
    job = json.loads(text)
    values = list(job.values())
    if len(values) == 1 and isinstance(values[0], dict):  # {PandaID: params}
        job = values[0]
except ValueError:  # jobSpecFileFormat cgi
    job = {k: v[0] for k, v in parse_qs(text).items()}


def split(key):
    return [x for x in str(job.get(key) or "").split(",") if x]


log_file = job.get("logFile")
scopes = dict(zip([lfn for lfn in split("outFiles") if lfn != log_file], split("scopeOut")))
if log_file and split("scopeLog"):
    scopes[log_file] = split("scopeLog")[0]

failed = 0
for lfn, src in files.items():
    scope = scopes.get(lfn)
    if not scope:
        print(f"[link_outputs] ERROR: no scope for {lfn} in {job_def}")
        failed += 1
        continue
    digest = hashlib.md5(f"{scope}:{lfn}".encode("latin_1")).hexdigest()
    dst = os.path.join(base_path.rstrip("/"), scope.replace(".", "/"), digest[0:2], digest[2:4], lfn)
    try:
        if os.path.exists(dst) and os.path.samefile(src, dst):
            print(f"[link_outputs] already linked: {dst}")
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = f"{dst}.tmp.{os.getpid()}"
        try:
            os.link(src, tmp)
            how = "linked"
        except OSError:
            shutil.copy2(src, tmp)
            how = "copied"
        os.replace(tmp, dst)
        print(f"[link_outputs] {how} {src} -> {dst}")
    except OSError as e:
        print(f"[link_outputs] ERROR: cannot link {src} -> {dst}: {e}")
        failed += 1
sys.exit(1 if failed else 0)
EOF_LINK
  link_rc=$?
  [ "$link_rc" -eq 0 ] || err "WARNING: some outputs were not linked to $GLOBUSIRI_E2E_BASE_PATH (rc=$link_rc)"
fi

exit $pilot_rc

