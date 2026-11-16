"""Optional advanced full-panel official SDK aggregation comparison."""

def sdk_aggregate_comparison(frame, spec, strict):
    try:
        from brain import operators
    except ImportError:
        return {'status': 'SDK_OPERATOR_UNAVAILABLE'}
    try:
        # Pass the exact raw=False frame to the official operator; do not silently clean it.
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = operators.aggregate_vector_data(frame, operation=spec['aggregate'], exclude_nan=True)
        if not isinstance(result, pd.DataFrame) or not result.index.equals(frame.index) or not result.columns.equals(frame.columns):
            return {'status': 'SDK_AGGREGATE_AXES_MISMATCH'}
        sdk = result.apply(pd.to_numeric, errors='coerce').to_numpy(dtype=float)
        if (result.notna().to_numpy() & np.isnan(sdk)).any(): return {'status': 'SDK_AGGREGATE_NONNUMERIC'}
        fs, fo = np.isfinite(strict), np.isfinite(sdk)
        both = fs & fo
        with np.errstate(over='ignore', invalid='ignore'):
            mismatch = both & ~np.isclose(strict, sdk, rtol=1e-12, atol=0, equal_nan=False)
        # Counts alone cannot distinguish rounding from substantial discrepancies.
        # Symmetric scaling avoids overflow and has no field-unit assumptions.
        with np.errstate(over='ignore', invalid='ignore', divide='ignore'):
            left, right = strict[both], sdk[both]
            absolute_error = np.abs(left - right)
            scale = np.maximum(np.abs(left), np.abs(right))
            relative_error = np.abs(np.divide(left, scale, out=np.zeros_like(left), where=scale != 0) -
                                    np.divide(right, scale, out=np.zeros_like(right), where=scale != 0))
        def error_summary(values):
            if not len(values): return [None, None]
            # Nearest order statistic preserves Inf without interpolation artifacts.
            return [float(np.quantile(values, .99, method='nearest')), float(np.max(values))]
        recovered = fo & ~fs
        example = None
        candidates = np.argwhere(recovered | mismatch)
        if len(candidates):
            i, j = candidates[0]
            raw = np.asarray(frame.iat[i, j])
            example = {'date': str(frame.index[i].date()), 'instrument': str(frame.columns[j]),
                       'length': int(raw.size), 'raw_head': raw.ravel()[:5].tolist(),
                       'strict': float(strict[i, j]), 'sdk': float(sdk[i, j])}
        return {'status': 'SDK_MEASURED', 'strict_finite': int(fs.sum()), 'sdk_finite': int(fo.sum()),
                'sdk_only_finite': int(recovered.sum()), 'strict_only_finite': int((fs & ~fo).sum()),
                'different_common': int(mismatch.sum()), 'sdk_inf': int(np.isinf(sdk).sum()),
                'absolute_error_p99_max': error_summary(absolute_error),
                'relative_error_p99_max': error_summary(relative_error),
                'relative_error_gt_1ppm': int((relative_error > 1e-6).sum()),
                'sdk_min_median_max': q(sdk), 'example': example}
    except Exception as exc:
        return {'status': 'SDK_AGGREGATE_' + error_detail(exc)}


