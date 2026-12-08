function worker(baseUrl, workerName, delaySeconds)
% Poll the dispatcher until stopped with Ctrl+C.
if nargin < 3
    delaySeconds = 0;
end
validateattributes(delaySeconds, {'numeric'}, {'scalar', '>=', 0, '<=', 8});

baseUrl = char(baseUrl);
workerName = char(workerName);
options = weboptions('MediaType', 'application/json', ...
    'ContentType', 'json', 'Timeout', 10);
identity = struct('worker', workerName);
fprintf('Worker %s at %s. Press Ctrl+C to stop.\n', workerName, baseUrl);
pending = [];
while true
    if isempty(pending)
        try
            reply = webwrite([baseUrl '/claim'], identity, options);
        catch problem
            fprintf(2, 'Dispatcher unavailable: %s\n', problem.message);
            pause(2);
            continue
        end
        task = reply.task;
        if isempty(task)
            pause(0.5);
            continue
        end
        pending = struct('worker', workerName, 'ticket', task.ticket);
        fprintf('Mandelbrot block %d: rows %d..%d\n', task.id, task.first, task.last);
        block = compute_mandelbrot(task.size, task.iterations, ...
            task.epsilon, task.first:task.last);
        % Convert MATLAB's column-major order to row-major for strip assembly.
        rows = block.';
        pending.pixels = matlab.net.base64encode(typecast(rows(:), 'uint8'));
        pause(delaySeconds);
    end

    try
        receipt = webwrite([baseUrl '/finish'], pending, options);
    catch problem
        fprintf(2, 'Retrying result submission: %s\n', problem.message);
        pause(2);
        continue
    end
    if ~receipt.accepted
        fprintf('Assignment expired. The dispatcher will use the reassigned result.\n');
    end
    pending = [];
end
end
