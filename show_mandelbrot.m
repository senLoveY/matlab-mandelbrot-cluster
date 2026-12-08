function [distributed, maxError] = show_mandelbrot(baseUrl, outputFile)
baseUrl = char(baseUrl);
result = webread([baseUrl '/results'], weboptions('ContentType', 'json'));
if ~isfield(result, 'size') || ~result.complete
    error('The dispatcher must finish a Mandelbrot run first.');
end

downloadClock = tic;
raw = webread([baseUrl '/matrix'], weboptions('ContentType', 'binary', 'Timeout', 60));
n = result.size;
assert(numel(raw) == 8*n*n, 'The downloaded matrix has an unexpected size.');
distributed = reshape(typecast(raw(:), 'double'), n, n).';
downloadSeconds = toc(downloadClock);

serialClock = tic;
serial = compute_mandelbrot(n, result.iterations, result.epsilon, 1:n);
serialSeconds = toc(serialClock);
assert(all(isfinite(distributed(:))), 'The distributed matrix has nonfinite values.');
maxError = max(abs(distributed(:) - serial(:)));
assert(maxError <= 1e-10, 'The distributed and sequential matrices differ.');
fprintf('Checked %d x %d pixels. Maximum absolute error: %.3g\n', n, n, maxError);
fprintf('Queue wall time: %.3f s; download: %.3f s; serial calculation: %.3f s\n', ...
    result.elapsedSeconds, downloadSeconds, serialSeconds);

figure('Name', 'Lab 10 — Mandelbrot set');
imagesc((1:n)/(n/2) - 1.6, (1:n)/(n/2) - 1, distributed);
axis image xy;
colormap(hot);
clim([0 1]);
xlabel('Re(C)');
ylabel('Im(C)');
title('Mandelbrot set - Lab 10');
if nargin >= 2 && ~isempty(outputFile)
    exportgraphics(gca, outputFile, 'Resolution', 200);
end
end
