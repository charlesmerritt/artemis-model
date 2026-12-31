# SQLite.jl 1.8.1 frees a prepared statement twice, and the process segfaults, when the garbage
# collector finalizes it on one thread while another closes its database: both read the handle
# before either clears it. FVSjl opens and closes databases throughout a run, so a process of
# several threads died about once in 50,000 runs. Here each side takes the handle first. SQLite
# allows the rest: sqlite3_close_v2 waits for statements still to be freed.
@eval SQLite begin
    function _take_handle!(w::StmtWrapper)
        GC.@preserve w begin
            p = Ptr{UInt}(pointer_from_objref(w))
            StmtHandle(Core.Intrinsics.atomic_pointerswap(p, UInt(0), :acquire_release))
        end
    end
    function finalize_statements!(db::DB)
        for w in keys(db.stmt_wrappers)
            C.sqlite3_finalize(_take_handle!(w))          # freeing C_NULL does nothing
        end
        empty!(db.stmt_wrappers)
    end
    _close_stmt!(stmt::Stmt) = (C.sqlite3_finalize(_take_handle!(stmt.stmt_wrapper)); nothing)
end
