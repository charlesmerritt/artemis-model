# Open, use and close databases on every thread under a busy garbage collector, for N seconds.
#   julia --threads 8 --project=<FVSjl> stress_sqlite_close.jl <seconds> [patched]
using FVSjl: DBInterface, SQLite
"patched" in ARGS && include(joinpath(@__DIR__, "../../pipeline/s4_fvs/sqlite_close_race.jl"))
const STOP = time() + parse(Float64, ARGS[1])
const N = Threads.Atomic{Int}(0)
function churn()
    while time() < STOP
        db = SQLite.DB(":memory:")
        for i in 1:40
            DBInterface.execute(db, "SELECT $i")
        end
        rand() < 0.05 && GC.gc(false)
        SQLite.close(db)
        Threads.atomic_add!(N, 1)
    end
end
@sync for _ in 1:Threads.nthreads()
    Threads.@spawn churn()
end
println("survived ", N[], " databases")
