# One long-lived FVSjl process for many single-stand keyfiles (`pipeline/s4_fvs/fvsjl.py` drives it).
#
#   julia --threads N --project=<FVSjl> fvsjl_worker.jl <jobs.tsv> <FVS_Data.db> <scratch dir>
#
# jobs.tsv has a line `run_hash <TAB> keyfile` per run. Standard output carries one record a line:
#
#   S <TAB> run_hash                      the run has started
#   R <TAB> run_hash <TAB> rows           it finished: its FVS_Summary2 rows, `;` between rows, `,` between COLUMNS
#   E <TAB> run_hash <TAB> message        it failed
#
# A keyfile is run as FVSsn runs it. Only its two database names change: threads share one
# working directory, so the relative names the keyfiles carry cannot be told apart.
using FVSjl
using FVSjl: DBInterface, SQLite
include("sqlite_close_race.jl")

const COLUMNS = "Year,RmvCode,Age,BA,MCuFt,RMCuFt"
const OK_STATUS = (0, 10)          # trajectory_library.FVS_OK_RETURNCODES
const IN_DB, OUT_DB = "\nFVS_Data.db\n", "\nFVS_Out.db\n"

function summary_rows(path)
    db = SQLite.DB(path)
    try
        rows = String[]
        for r in DBInterface.execute(db, "SELECT $COLUMNS FROM FVS_Summary2 ORDER BY rowid")
            any(ismissing, r) && error("NULL in FVS_Summary2")
            push!(rows, join((r[i] for i in 1:6), ','))
        end
        return rows
    finally
        SQLite.close(db)
    end
end

function run_one(hash, keyfile, data_db, scratch)
    dir = joinpath(scratch, hash)
    mkpath(dir)
    try
        text = read(keyfile, String)
        for name in (IN_DB, OUT_DB)
            count(name, text) == 1 || return "E\t$hash\tthe keyfile does not name $(strip(name)) once"
        end
        out = joinpath(dir, "out.db")
        key = joinpath(dir, "run.key")
        write(key, replace(text, IN_DB => "\n$data_db\n", OUT_DB => "\n$out\n"))
        status = Ref(0)
        run_keyfile(key; variant = FVSjl.Southern(), status = status)
        status[] in OK_STATUS || return "E\t$hash\tFVS stop code $(status[])"
        isfile(out) || return "E\t$hash\tno FVS_Out.db (rc=$(status[]))"
        rows = summary_rows(out)
        isempty(rows) && return "E\t$hash\tempty FVS_Summary2"
        return "R\t$hash\t" * join(rows, ';')
    catch e
        e isa InterruptException && rethrow()
        return "E\t$hash\t" * first(replace(sprint(showerror, e), r"\s+" => ' '), 300)
    finally
        rm(dir; recursive = true, force = true)
    end
end

function main(jobs_file, data_db, scratch)
    jobs = Tuple.(split.(readlines(jobs_file), '\t'))
    next = Threads.Atomic{Int}(1)
    out = ReentrantLock()
    say(line) = @lock out (println(stdout, line); flush(stdout))
    @sync for _ in 1:Threads.nthreads()
        Threads.@spawn while (i = Threads.atomic_add!(next, 1)) <= length(jobs)
            hash, keyfile = jobs[i]
            say("S\t$hash")
            say(run_one(hash, keyfile, data_db, scratch))
        end
    end
end

main(ARGS...)
