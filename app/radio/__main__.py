"""Radio CLI, including the private Windows-safe worker entry point."""
import argparse
import json
from .store import GROUPS, status, cancel, Conflict, process_lock
from .jobs import JobSpec, coverage, launch, resume
from .weights import prepare


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command",required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--groups",nargs="+",choices=GROUPS,default=list(GROUPS))
    prep.add_argument("--download",action="store_true")
    start = sub.add_parser("start")
    start.add_argument("--groups",nargs="+",choices=GROUPS,default=list(GROUPS))
    start.add_argument("--windows",type=int,choices=[3,5,7],default=5)
    start.add_argument("--device",choices=["auto","cpu","cuda"],default="auto")
    start.add_argument("--mode",choices=["sample","missing","rebuild","retry_failed"],default="sample")
    start.add_argument("--count",type=int,default=20)
    start.add_argument("--seed",type=int,default=0)
    start.add_argument("--ids",type=int,nargs="+")
    f = sub.add_parser("features")
    f.add_argument("--windows",type=int,choices=[3,5,7],default=5)
    s = sub.add_parser("status")
    s.add_argument("id",nargs="?")
    c = sub.add_parser("cancel")
    c.add_argument("id")
    b = sub.add_parser("benchmark",help="Compare decode strategies on at most 10 local IDs")
    b.add_argument("--ids",type=int,nargs="+",required=True)
    b.add_argument("--windows",type=int,choices=[3,5,7],default=5)
    r = sub.add_parser("resume")
    r.add_argument("id")
    w = sub.add_parser("worker")
    w.add_argument("id")
    args = parser.parse_args()
    try:
        if args.command=="prepare":
            from app.config import settings
            with process_lock(settings.data_dir):
                current = status(data=settings.data_dir)
                if current and current['state'] in ('queued','running'):
                    raise Conflict('Radio job is active')
                prepare(args.groups,args.download)
            result = {"prepared":args.groups}
        elif args.command=="start":
            spec = vars(args).copy()
            spec.pop("command")
            result = {"id":launch(JobSpec(**spec))}
        elif args.command=="features":
            result = coverage(args.windows)
        elif args.command=="status":
            result = status(args.id)
        elif args.command=="cancel":
            result = {"cancel_requested":cancel(args.id)}
        elif args.command=="benchmark":
            from .benchmark import benchmark
            result = benchmark(args.ids,args.windows)
        elif args.command=="resume":
            result = {"id":resume(args.id)}
        else:
            try:
                from .worker import execute
            except ImportError:
                from .store import update_job
                update_job(args.id, {"error":"Full radio dependencies unavailable; install requirements-radio.txt"}, "failed")
                return
            execute(args.id)
            return
        print(json.dumps(result,ensure_ascii=True,indent=2))
    except (Conflict,ValueError,RuntimeError,OSError) as exc:
        parser.exit(1,str(exc)+"\n")


if __name__=="__main__":
    main()
