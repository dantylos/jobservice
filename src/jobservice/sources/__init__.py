from jobservice.sources.djinni import Djinni
from jobservice.sources.dou import Dou
from jobservice.sources.euremotejobs import EuRemoteJobs
from jobservice.sources.jenprace import JenPrace
from jobservice.sources.jobscz import JobsCz
from jobservice.sources.nextleveljobs import NextLevelJobs
from jobservice.sources.nofluffjobs import NoFluffJobs
from jobservice.sources.remoteok import RemoteOk
from jobservice.sources.startupjobs import StartupJobs
from jobservice.sources.weworkremotely import WeWorkRemotely

SOURCES = {
    s.name: s
    for s in (
        JobsCz,
        StartupJobs,
        JenPrace,
        Dou,
        Djinni,
        NoFluffJobs,
        EuRemoteJobs,
        NextLevelJobs,
        WeWorkRemotely,
        RemoteOk,
    )
}

__all__ = [
    "SOURCES",
    "Djinni",
    "Dou",
    "EuRemoteJobs",
    "JenPrace",
    "JobsCz",
    "NextLevelJobs",
    "NoFluffJobs",
    "RemoteOk",
    "StartupJobs",
    "WeWorkRemotely",
]
