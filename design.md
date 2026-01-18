# Async Device Creation Design

## Problem Statement

When multiple overlaybd devices are created concurrently, they serialize at the `dev_open()` callback level. This causes poor latency when creating many devices simultaneously (e.g., starting multiple containers at once).

### Root Cause Analysis

1. `TCMULoop::on_accept()` calls `tcmulib_master_fd_ready(ctx)`
2. `tcmulib_master_fd_ready()` is a libtcmu C function (not photon-aware)
3. It calls `dev_open()` callbacks **sequentially** for each pending device event
4. `dev_open()` blocks while `create_image_file()` runs (the slow part: opening layers, remote fetches, index merging)
5. Even with photon coroutines, the serialization happens at the tcmulib level

### Current Call Flow

```
main()
  └─> TCMULoop (photon event loop)
        └─> on_accept()
              └─> tcmulib_master_fd_ready(ctx)  [libtcmu - blocking C code]
                    └─> dev_open()  [called synchronously]
                          └─> create_image_file()  [SLOW]
                                └─> open_lowers()  [opens all layers, merges indexes]
```

## Design Decision

### Key Insight

The `tcmu_dev_set_block_size()` and `tcmu_dev_set_num_lbas()` functions only store values locally in the `tcmu_device` struct. They do **not** communicate with the kernel. The kernel discovers device geometry via the `READ_CAPACITY_16` SCSI command, which is handled in `cmd_handler()`.

This means we can:
1. Return from `dev_open()` immediately with placeholder values
2. Initialize the `ImageFile` in a background thread
3. Block SCSI commands that need the `ImageFile` until initialization completes

### Solution: Async Device Initialization

#### Modified `obd_dev` Structure

```cpp
enum InitState {
    INIT_PENDING = 0,   // Initialization in progress
    INIT_READY = 1,     // Initialization completed successfully
    INIT_FAILED = -1    // Initialization failed
};

struct obd_dev {
    ImageFile *file;
    TCMUDevLoop *loop;
    uint32_t aio_pending_wakeups;
    uint32_t inflight;
    std::thread *work;
    photon::semaphore start, end;

    // NEW: Async initialization fields
    std::atomic<int> init_state{INIT_PENDING};
    std::thread *init_thread{nullptr};
    std::string init_error;
    std::mutex init_mutex;
    std::condition_variable init_cv;
};
```

#### Modified `dev_open()` Flow

```
dev_open(dev):
  1. Create obd_dev with init_state = 0 (pending)
  2. Set placeholder values:
     - tcmu_dev_set_block_size(dev, 512)
     - tcmu_dev_set_num_lbas(dev, 0)
  3. Spawn background std::thread for initialization:
     - photon::init() in new thread
     - create_image_file()
     - Update obd_dev->file
     - Set init_state = 1 (ready) or -1 (failed)
  4. Start TCMUDevLoop (command handler)
  5. Return 0 immediately
```

#### Helper Function: `wait_for_init()`

```cpp
static bool wait_for_init(obd_dev *odev) {
    int state = odev->init_state.load(std::memory_order_acquire);
    if (state == INIT_READY) return true;
    if (state == INIT_FAILED) return false;

    // Photon-friendly polling - yields to other coroutines
    while ((state = odev->init_state.load(std::memory_order_acquire)) == INIT_PENDING) {
        photon::thread_usleep(1000);  // 1ms sleep
    }
    return state == INIT_READY;
}
```

#### Modified `cmd_handler()` Flow

```
cmd_handler(dev, cmd):
  1. Get obd_dev from tcmu_dev_get_private(dev)
  2. Handle commands that don't need ImageFile (INQUIRY, MODE_SENSE, etc.) - return immediately
  3. For commands that need ImageFile:
     a. Call wait_for_init(odev)
     b. If returns false (init failed): return TCMU_STS_HW_ERR
     c. Proceed with normal command handling using odev->file
```

### Commands That Need ImageFile

These commands must wait for initialization:
- `READ_CAPACITY_16` (needs `num_lbas`, `block_size`)
- `READ_6/10/12/16` (needs `file->preadv`)
- `WRITE_6/10/12/16` (needs `file->pwritev`)
- `SYNCHRONIZE_CACHE` (needs `file->fdatasync`)
- `WRITE_SAME` (needs `file->fallocate`)

These commands can proceed without ImageFile:
- `INQUIRY`
- `TEST_UNIT_READY` (returns NOT_HANDLED if still initializing, HW_ERR if failed)
- `MODE_SENSE`
- `MODE_SELECT`
- `MAINTENANCE_IN/OUT`

### Thread Safety Considerations

1. `ImageService::create_image_file()` must be thread-safe (multiple devices initializing concurrently)
2. Each init thread has its own photon runtime (`photon::init()` per thread)
3. `init_state` uses `std::atomic<int>` for lock-free status checks
4. Commands wait on initialization using a busy-wait with `photon::thread_usleep()` to allow other coroutines to run

### Error Handling

If initialization fails:
1. `init_state` is set to -1
2. `init_error` contains the error message
3. Commands return `TCMU_STS_HW_ERR` or similar SCSI error
4. `dev_close()` cleans up the partially initialized device

### Modified `dev_close()` Flow

```
dev_close(dev):
  1. If init_thread is running, wait for it to complete
  2. Clean up init_thread
  3. Existing cleanup (loop, file, etc.)
```

## Benefits

1. Multiple `dev_open()` calls return immediately, allowing concurrent initialization
2. Each device initializes in its own thread with its own photon runtime
3. Commands are blocked only for devices still initializing, not globally
4. No changes required to tcmulib or kernel

## Limitations

1. Commands to an initializing device will block until ready
2. Slightly higher memory usage due to multiple photon runtimes
3. `create_image_file()` must be thread-safe (needs verification)
