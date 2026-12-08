function W = compute_mandelbrot(n, iterations, epsilon, rowIndices)
% Lab 10, task 1. Use the same coordinates and initial Z as the report.
realCoordinates = (1:n) ./ (n/2) - 1.6;
imagCoordinates = rowIndices ./ (n/2) - 1;
[realPart, imagPart] = meshgrid(realCoordinates, imagCoordinates);
C = complex(realPart, imagPart);
Z = C;
W = zeros(size(C));
active = 1:numel(W);
for iteration = 1:iterations
    Z(active) = Z(active) .* Z(active) + C(active);
    W(active) = exp(-abs(Z(active)));
    active = active(W(active) > epsilon);
end
end
